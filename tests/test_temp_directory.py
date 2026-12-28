import builtins
import errno
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests import htslib_helpers
from tests.disk_volumes import GIB, Volumes
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_bytes
from wgsextract_cli import api
from wgsextract_cli.commands.vcf import compare, compare_inputs
from wgsextract_cli.core import dependency_checks, process_registry
from wgsextract_cli.core.alignment import samtools_commands
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.temp_directory import (
    configured_temp_directory,
    run_temporary_directory,
    scratch_directory,
)
from wgsextract_cli.core.utils import WGSExtractError, popen, run_command
from wgsextract_cli.main import main

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


@cache
def _module_source_digest() -> bytes:
    return hashlib.sha256(
        Path(__file__).read_bytes() + Path(htslib_helpers.__file__).read_bytes()
    ).digest()


@pytest.fixture
def volumes(monkeypatch) -> Volumes:
    return Volumes(monkeypatch)


def _reads(capsys, *argv: str) -> dict:
    """Run a ``reads`` command in-process and return its --json result manifest."""
    try:
        main(["reads", *argv, "--json"])
    except SystemExit:
        pass
    return json.loads(capsys.readouterr().out)


@contextmanager
def _python_writes(monkeypatch) -> Iterator[set[Path]]:
    """Observe successful Python write opens synchronously: short-lived
    scratch files can disappear before a directory-polling thread runs."""
    paths: set[Path] = set()

    def observe(open_file):
        def opened(file, mode="r", *args, **kwargs):
            stream = open_file(file, mode, *args, **kwargs)
            if isinstance(file, (str, os.PathLike)) and any(
                flag in mode for flag in "wax+"
            ):
                paths.add(Path(file).resolve())
            return stream

        return opened

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", observe(builtins.open))
        patch.setattr(io, "open", observe(io.open))
        yield paths


@contextmanager
def _files_seen_under(*folders: Path) -> Iterator[dict[Path, set[str]]]:
    """Record every file that appears under each folder while the block runs.
    Small spills last only some 20 ms, which a delayed 2 ms poll can miss, so
    collate's reader starts once they are seen: until then the unread output
    keeps collate, and its spills, waiting."""
    seen: dict[Path, set[str]] = {folder: set() for folder in folders}
    done = threading.Event()

    def poll() -> None:
        while not done.wait(0.002):
            for folder, names in seen.items():
                for root, _dirs, files in os.walk(folder):
                    names.update(
                        os.path.relpath(os.path.join(root, f), folder) for f in files
                    )

    start = process_registry.ProcessRegistry.spawn

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        process = start(self, key, command, **kwargs)
        if len(command) > 1 and command[1] == "collate":
            deadline = time.monotonic() + 10
            while (
                not any(_spills(names.copy()) for names in seen.values())
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.001)
        return process

    watcher = threading.Thread(target=poll)
    watcher.start()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(process_registry.ProcessRegistry, "spawn", spawn)
            yield seen
    finally:
        done.set()
        watcher.join()


# The temporary files samtools sort and collate, and sambamba sort, spill.
_SPILL = re.compile(r"((\.tmp|^collate|^sort)\.\d+\.bam|^stdin\.\d+)$")


def _spills(names: set[str]) -> set[str]:
    return {name for name in names if _SPILL.search(Path(name).name)}


def _fast_write_fasta(path: Path, contigs: dict[str, str]) -> Path:
    if _pysam is None:
        return write_fasta(path, contigs)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for name, seq in contigs.items():
            stream.write(f">{name}\n{seq}\n")
    _pysam.faidx(str(path))
    return path


def _fast_sam_to_bam(lines: list[str], bam_path: Path) -> str:
    if _pysam is None:
        return sam_to_bam(lines, bam_path)
    bam_path.parent.mkdir(parents=True, exist_ok=True)
    sam_path = bam_path.with_suffix(".sam")
    sam_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    unsorted = bam_path.with_suffix(".unsorted.bam")
    prev = _pysam.set_verbosity(0)
    try:
        with (
            _pysam.AlignmentFile(str(sam_path), "r") as src,
            _pysam.AlignmentFile(str(unsorted), "wb", template=src) as dst,
        ):
            for rec in src:
                dst.write(rec)
        _pysam.sort("-o", str(bam_path), str(unsorted))
        _pysam.index(str(bam_path))
    finally:
        _pysam.set_verbosity(prev)
        unsorted.unlink(missing_ok=True)
        sam_path.unlink(missing_ok=True)
    return str(bam_path)


def _write_paired_bam_files(
    root: Path, pairs: int, *, with_cram: bool = False
) -> tuple[str, str]:
    rng = random.Random(7)
    genome = "".join(rng.choices("ACGT", k=20_000))
    ref = _fast_write_fasta(root / "ref.fa", {"chr1": genome})
    (root / "in").mkdir(exist_ok=True)
    bam_path = root / "in" / "sample.bam"
    if _pysam is not None:
        hdr = {
            "HD": {"VN": "1.6", "SO": "unsorted"},
            "SQ": [{"SN": "chr1", "LN": len(genome)}],
            "RG": [{"ID": "rg", "SM": "sample"}],
        }
        unsorted = bam_path.with_suffix(".unsorted.bam")
        quals = _pysam.qualitystring_to_array("I" * 100)
        prev = _pysam.set_verbosity(0)
        try:
            with _pysam.AlignmentFile(str(unsorted), "wb", header=hdr) as out:
                for i in range(pairs):
                    start = rng.randrange(len(genome) - 300)
                    mate = start + 200
                    for flag, pos, mpos, tlen, seq in (
                        (99, start, mate, 300, genome[start : start + 100]),
                        (147, mate, start, -300, genome[mate : mate + 100]),
                    ):
                        rec = _pysam.AlignedSegment(out.header)
                        rec.query_name = f"p{i}"
                        rec.flag = flag
                        rec.reference_id = 0
                        rec.reference_start = pos
                        rec.mapping_quality = 60
                        rec.cigar = ((0, 100),)
                        rec.next_reference_id = 0
                        rec.next_reference_start = mpos
                        rec.template_length = tlen
                        rec.query_sequence = seq
                        rec.query_qualities = quals
                        rec.set_tag("RG", "rg")
                        out.write(rec)
            _pysam.sort("-o", str(bam_path), str(unsorted))
            _pysam.index(str(bam_path))
        finally:
            _pysam.set_verbosity(prev)
            unsorted.unlink(missing_ok=True)
        bam = str(bam_path)
    else:
        lines = [f"@SQ\tSN:chr1\tLN:{len(genome)}", "@RG\tID:rg\tSM:sample"]
        for i in range(pairs):
            start = rng.randrange(len(genome) - 300)
            mate = start + 200
            lines += [
                f"p{i}\t99\tchr1\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}\tRG:Z:rg",
                f"p{i}\t147\tchr1\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}\tRG:Z:rg",
            ]
        bam = sam_to_bam(lines, bam_path)
    if with_cram:
        cram = str(root / "in" / "sample.cram")
        run_command(["samtools", "view", "-C", "-T", str(ref), "-o", cram, bam])
        return str(ref), cram
    return str(ref), bam


def _prepare_paired_bam(
    dest: Path, pairs: int = 6_000, *, with_cram: bool = False
) -> tuple[str, str]:
    samtools = get_tool_path("samtools")
    assert samtools is not None
    if not cacheable_tool(samtools):
        return _write_paired_bam_files(dest, pairs, with_cram=with_cram)

    # Share one prepared entry (BAM + CRAM) for the default sort-spill size so
    # `.bam` and `.cram` tests don't build the same BAM twice on a cold runner.
    include_cram = with_cram or pairs == 6_000
    names: tuple[str, ...] = (
        ("ref.fa", "ref.fa.fai", "in/sample.bam", "in/sample.bam.bai", "in/sample.cram")
        if include_cram
        else ("ref.fa", "ref.fa.fai", "in/sample.bam", "in/sample.bam.bai")
    )
    key = _module_source_digest() + f"paired-bam:{pairs}:{include_cram}".encode()

    def build(staging: Path) -> None:
        _write_paired_bam_files(staging, pairs, with_cram=include_cram)

    cached = prepared_files(key, samtools, names, build)
    copy_names = (
        names
        if with_cram
        else ("ref.fa", "ref.fa.fai", "in/sample.bam", "in/sample.bam.bai")
    )
    for rel in copy_names:
        copy_prepared(cached / rel, dest / rel)
    source = dest / "in" / ("sample.cram" if with_cram else "sample.bam")
    return str(dest / "ref.fa"), str(source)


@pytest.fixture
def paired_bam(tmp_path) -> Callable[[int], tuple[str, str]]:
    """Make a reference and an indexed BAM of FR pairs mapped to it. The
    default 6k pairs make a 1 MB sort spill >=2 files to disk."""

    def make(pairs: int = 6_000) -> tuple[str, str]:
        return _prepare_paired_bam(tmp_path, pairs)

    return make


@pytest.fixture
def folders(tmp_path) -> tuple[Path, Path]:
    output, scratch = tmp_path / "out", tmp_path / "scratch"
    output.mkdir()
    scratch.mkdir()
    return output, scratch


def _failure(result: dict) -> str:
    assert result["status"] == "failed", result["error"]
    return result["error"]["message"]


@needs_tools("samtools")
@pytest.mark.parametrize(
    ("command", "spill_gb", "final_gb"),
    # A 4 GiB input: a coordinate sort spills 2x and writes 1x; a name sort
    # (collate) spills 2.45x, and its FASTQs are about the input's size.
    [
        (["sort", "--memory", "1M"], 8, 4),
        (
            [
                "convert",
                "--to",
                "fastq",
                "--r1",
                "a.fq.gz",
                "--r2",
                "b.fq.gz",
                "--memory",
                "1G",
            ],
            9,
            4,
        ),
        (["convert", "--to", "ubam", "--memory", "1M"], 9, 4),
    ],
    ids=["coordinate", "name", "ubam"],
)
@pytest.mark.parametrize("short", [None, "scratch", "output"])
def test_bam_sort_budgets_spills_on_the_tmp_dir_volume_separately(
    capsys, volumes, paired_bam, folders, command, spill_gb, final_gb, short
):
    # Collate (reads convert --to fastq) always spills, and budget refusals exit before tools run.
    pairs = 500 if (short is not None or "fastq" in command) else 6_000
    _, bam = paired_bam(pairs)
    output, scratch = folders
    volumes.sizes[Path(bam)] = 4 * GIB
    # Room for exactly one budget per volume; a shared one would need the sum.
    volumes.free[scratch] = spill_gb - (short == "scratch")
    volumes.free[output] = final_gb - (short == "output")
    argv = [*command, "--input", bam, "--outdir", str(output)]
    with _files_seen_under(scratch, output) as seen:
        result = _reads(capsys, *argv, "--tmp-dir", str(scratch),
                             "--threads", "1")  # fmt: skip
    if short is None:
        assert result["status"] == "ok", result["error"]
        assert {Path(o["path"]).parent for o in result["outputs"]} == {output}
        # The sorter's or collate's spills went to --tmp-dir, not the output.
        assert _spills(seen[scratch])
        assert not _spills(seen[output])
        assert all(
            len(Path(name).parts) == 1
            or Path(name).parts[0] == "manifests"
            or Path(name).parts[0].startswith(".wgse_alignment_")
            for name in seen[output]
        )
        assert not list(output.glob(".wgse_alignment_*"))
    else:
        message = _failure(result)
        directory, needed = (
            (scratch, spill_gb) if short == "scratch" else (output, final_gb)
        )
        assert str(directory) in message and f"~{needed} GB" in message
        assert not seen[scratch] and not seen[output]
    assert list(scratch.iterdir()) == []


@needs_tools("samtools", "bwa", "minimap2", "bgzip")
@pytest.mark.parametrize(
    ("options", "compressed_ref", "budgets"),
    # A 4 GiB input: extraction spills 9 GB and writes 4 GB of FASTQ; the
    # alignment writes a 4 GB BAM. (output GB, --tmp-dir GB)
    [
        # Compressed reference: minimap2 stages FASTQs on --tmp-dir.
        (["--aligner", "minimap2"], True, (4, 4 + 9)),
        # Kept FASTQs are outputs; extraction spills stay on --tmp-dir.
        (["--aligner", "bwa", "--keep-fastq"], False, (4 + 4, 9)),
        # Streaming: no FASTQs are written at all.
        (["--aligner", "minimap2"], False, (4, 9)),
    ],
    ids=["files", "keep-fastq", "streaming"],
)
@pytest.mark.parametrize("short", [None, "scratch", "output"])
def test_realign_budgets_output_and_staging_volumes_separately(
    capsys,
    monkeypatch,
    ram,
    volumes,
    paired_bam,
    folders,
    options,
    compressed_ref,
    budgets,
    short,
):
    ram(16 * GIB)
    if "--aligner" in options and options[options.index("--aligner") + 1] == "bwa":
        # Avoid probing unused bwa-mem2 (whose Bioconda launcher sleeps 1 s);
        # this test budgets --aligner bwa --keep-fastq against bwa directly.
        real_get_tool = dependency_checks.get_tool_path
        monkeypatch.setattr(
            dependency_checks,
            "get_tool_path",
            lambda tool: None if tool == "bwa-mem2" else real_get_tool(tool),
        )
    # Collate always spills, however few the reads.
    ref, bam = paired_bam(500)
    if compressed_ref:
        # #1125: a compressed reference is not eligible for paired streaming.
        fast_bgzip_bytes(Path(ref + ".gz"), Path(ref).read_bytes())
        ref += ".gz"
    output, scratch = folders
    volumes.sizes[Path(bam)] = 4 * GIB
    volumes.free[output] = budgets[0] - (short == "output")
    volumes.free[scratch] = budgets[1] - (short == "scratch")
    argv = ["realign", "--input", bam, "--ref", ref, "--outdir", str(output)]
    with _files_seen_under(scratch, output) as seen:
        result = _reads(capsys, *argv, *options, "--tmp-dir", str(scratch),
                             "--threads", "1", "--memory", "1G")  # fmt: skip
    if short is None:
        assert result["status"] == "ok", result["error"]
        assert (output / "sample_aligned.bam").is_file()
        # Spills go to --tmp-dir; only file mode also stages the mate FASTQs.
        assert _spills(seen[scratch])
        assert not _spills(seen[output])
        mates = {"sample_R1.fastq.gz", "sample_R2.fastq.gz"}
        assert {Path(name).name for name in seen[scratch]} & mates == (
            mates if compressed_ref else set()
        )
        assert all(
            len(Path(name).parts) == 1 or Path(name).parts[0] == "manifests"
            for name in seen[output]
        )
    else:
        message = _failure(result)
        directory, needed = (scratch, budgets[1]) if short == "scratch" else (
            output, budgets[0])  # fmt: skip
        if short == "scratch" and not compressed_ref and "--keep-fastq" not in options:
            # Streaming that doesn't fit falls back to staging the FASTQs.
            needed = 4 + 9
        assert f"~{needed} GiB disk on {directory}" in message
        assert not (output / "sample_aligned.bam").exists()
    assert list(scratch.iterdir()) == []


def _write_ont_cram(root: Path) -> tuple[str, Path, Path]:
    genome = "".join(random.Random(474).choices("ACGT", k=20_000))
    ref = _fast_write_fasta(root / "ref.fa", {"chr1": genome})
    reads = [genome[i : i + 3_000] for i in range(0, 15_000, 1_500)]
    bam = _fast_sam_to_bam(
        [f"@SQ\tSN:chr1\tLN:{len(genome)}", "@RG\tID:r\tPL:ONT\tSM:s"]
        + [
            f"a18d071b-8bb9-42fe-b929-1f24cfe1d05{i}\t4\t*\t0\t0\t*\t*\t0\t0\t"
            f"{read}\t{'5' * len(read)}\tRG:Z:r"
            for i, read in enumerate(reads)
        ],
        root / "ont.bam",
    )
    cram = root / "ont.cram"
    run_command(["samtools", "view", "-C", "-T", ref, "-o", cram, bam])
    fastq = root / "ont.fastq"
    run_command(["samtools", "fastq", "--reference", ref, "-0", fastq, cram])
    return str(ref), cram, fastq


def _ont_cram(tmp_path: Path) -> tuple[str, Path, Path]:
    """A reference and an unaligned ONT CRAM (plus FASTQ) of ten 3 kb reads."""
    samtools = get_tool_path("samtools")
    assert samtools is not None
    if not cacheable_tool(samtools):
        return _write_ont_cram(tmp_path)

    names = ("ref.fa", "ref.fa.fai", "ont.bam", "ont.bam.bai", "ont.cram", "ont.fastq")
    key = _module_source_digest() + b"ont-cram-v2"

    def build(staging: Path) -> None:
        _write_ont_cram(staging)

    cached = prepared_files(key, samtools, names, build)
    for name in names:
        copy_prepared(cached / name, tmp_path / name)
    return str(tmp_path / "ref.fa"), tmp_path / "ont.cram", tmp_path / "ont.fastq"


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("reads", ["cram", "r1"])
def test_small_long_read_realign_fits_under_a_gib_of_free_space(
    capsys, monkeypatch, tmp_path, volumes, folders, reads
):
    """#484 review: the long-read guard rounded every run up to 1 GB per
    volume, and with --r1 sized the short-read guard from the 100 GB CRAM."""
    real_memory = psutil.virtual_memory
    monkeypatch.setattr(
        psutil, "virtual_memory", lambda: real_memory()._replace(available=64 * GIB)
    )
    ref, cram, fastq = _ont_cram(tmp_path)
    output, scratch = folders
    volumes.free[output] = volumes.free[scratch] = 0.5
    r1 = []
    if reads == "r1":
        volumes.sizes[cram] = 100 * 10**9
        r1 = ["--r1", str(fastq), "--platform", "ont"]
    result = _reads(
        capsys, "realign", "--input", str(cram), "--ref", ref, *r1,
        "--outdir", str(output), "--format", "CRAM", "--tmp-dir", str(scratch),
        "--threads", "1", "--memory", "256M",
    )  # fmt: skip
    assert result["status"] == "ok", result["error"]


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("short", [None, "scratch", "output"])
@pytest.mark.usefixtures("reference_memory_capacity")
def test_long_read_cram_realign_budgets_its_spills_and_cram_output(
    capsys, monkeypatch, tmp_path, volumes, folders, short
):
    """#474: a 100 GB ONT CRAM -> CRAM realign with --tmp-dir was refused for
    ~363 GB of scratch. Its reads stream into minimap2 -Y and the sorter: the
    spills come to ~3x the input CRAM and the CRAM output to ~1.8x."""
    real_memory = psutil.virtual_memory
    monkeypatch.setattr(
        psutil, "virtual_memory", lambda: real_memory()._replace(available=64 * GIB)
    )
    ref, cram, _ = _ont_cram(tmp_path)
    decoding = tmp_path / "OneDrive" / "decode.fa"
    decoding.parent.mkdir()
    shutil.copyfile(ref, decoding)
    shutil.copyfile(ref + ".fai", str(decoding) + ".fai")
    output, scratch = folders
    volumes.sizes[cram] = 100 * 10**9
    # (output GB, --tmp-dir GB): 1.8e11 B of CRAM; 3e11 B of spills plus the
    # 32 spill files samtools sort merges beside them.
    # test_long_read_disk_covers_the_measured_spills_and_cram_output anchors
    # these ratios to the measurements.
    budgets = (168, 285)
    volumes.free[output] = budgets[0] - (short == "output")
    volumes.free[scratch] = budgets[1] - (short == "scratch")
    result = _reads(
        capsys, "realign", "--input", str(cram), "--ref", ref, "--input-ref", str(decoding),
        "--outdir", str(output), "--format", "CRAM", "--tmp-dir", str(scratch),
        "--threads", "1", "--memory", "256M",
    )  # fmt: skip
    if short is None:
        assert result["status"] == "ok", result["error"]
        assert (output / "ont_aligned.cram").is_file()
        # #1727: decoding the CRAM can use a different reference than alignment.
        assert any(
            warning["code"] == "cloud_synced_storage"
            and Path(warning["details"]["path"]) == decoding.parent
            and warning["details"]["role"] == "reference"
            for warning in result["warnings"]
        )
    else:
        message = _failure(result)
        directory, needed = (scratch, budgets[1]) if short == "scratch" else (
            output, budgets[0])  # fmt: skip
        assert f"~{needed} GiB disk on {directory}" in message
        assert not (output / "ont_aligned.cram").exists()


@needs_tools("samtools")
@pytest.mark.parametrize("failure", [False, True], ids=["ok", "failed"])
@pytest.mark.parametrize("suffix", [".bam", ".cram"])
def test_tmp_dir_overrides_the_configured_one_for_one_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    folders: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    failure: bool,
    suffix: str,
) -> None:
    # #1449: use samtools on every platform for its spill count diagnostic,
    # which persists in the run log even when final output creation fails.
    monkeypatch.setattr(
        samtools_commands,
        "get_tool_path",
        lambda tool: None if tool == "sambamba" else get_tool_path(tool),
    )
    ref, source = _prepare_paired_bam(tmp_path, 6_000, with_cram=(suffix == ".cram"))
    output, chosen = folders
    sorted_file = output / f"sample_sorted{suffix}"
    gone = json.dumps(str(tmp_path / "gone"))
    config = tmp_path / "config.toml"
    config.write_text(f"temp_directory = {gone}\n", encoding="utf-8")
    if failure:
        # The sort spills, then can't write its output.
        sorted_file.mkdir()
    argv = ["sort", "--input", source, "--ref", ref, "--outdir", str(output),
            "--memory", "1M", "--threads", "1", "--config", str(config)]  # fmt: skip
    assert "gone" in _failure(_reads(capsys, *argv))
    log = tmp_path / "sort.log"
    result = _reads(capsys, *argv, "--tmp-dir", str(chosen), "--log-file", str(log))
    if failure:
        assert sorted_file.name in _failure(result)
        assert sorted_file.is_dir()
    else:
        assert result["status"] == "ok", result["error"]
        assert sorted_file.is_file()
    diagnostics = log.read_text(encoding="utf-8")
    assert re.search(r"merging from [1-9]\d* files", diagnostics), diagnostics
    provenance = json.loads(
        log.with_suffix(".log.provenance.json").read_text(encoding="utf-8")
    )
    sorts = [
        cmd
        for cmd in provenance["commands"]
        if any(
            Path(executable).stem == "samtools" and subcommand == "sort"
            for executable, subcommand in zip(cmd, cmd[1:], strict=False)
        )
    ]
    assert len(sorts) == 1, provenance["commands"]
    (sort_cmd,) = sorts
    # contract: samtools uses -T as the spill directory/prefix for this run.
    assert "-T" in sort_cmd, sort_cmd
    prefix = Path(sort_cmd[sort_cmd.index("-T") + 1])
    assert prefix.resolve().is_relative_to(chosen.resolve())
    # The run's workspace is removed, also after a failure, and the override
    # is not saved.
    assert list(chosen.iterdir()) == []
    assert config.read_text(encoding="utf-8") == f"temp_directory = {gone}\n"


def test_child_commands_inherit_the_runs_workspace(tmp_path):
    from wgsextract_cli.core.config import config_args

    with run_temporary_directory(tmp_path):
        workspace = configured_temp_directory()
        assert workspace is not None
        assert Path(workspace).parent == tmp_path
        # contract: a child wgsextract run must spill to the same --tmp-dir.
        assert config_args()[-2:] == ["--tmp-dir", workspace]
    assert list(tmp_path.iterdir()) == []


def test_invalid_temp_directory_fails_before_starting_tools(tmp_path):
    with (
        pytest.raises(WGSExtractError, match="must exist and be writable"),
        run_temporary_directory(tmp_path / "missing"),
    ):
        pytest.fail("the command started")


def test_gatk_workspace_uses_the_selected_volume(tmp_path):
    from wgsextract_cli.commands.call.gatk import _gatk_tmp_dir

    with run_temporary_directory(tmp_path):
        directory = _gatk_tmp_dir()
        assert Path(directory).resolve().is_relative_to(tmp_path.resolve())
        shutil.rmtree(directory)
    assert list(tmp_path.iterdir()) == []


def test_2656_gatk_short_path_sets_win32_signature_and_rejects_truncation(
    tmp_path, monkeypatch
):
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    from wgsextract_cli.commands.call import gatk

    spaced = tmp_path / "Scratch space"
    spaced.mkdir()
    loaded: list[tuple[str, bool]] = []
    outcome = {"mode": "truncate"}

    def get_short_path(path, buffer, size):
        if outcome["mode"] == "truncate":
            return size + 10
        buffer.value = path.replace("Scratch space", "SCRATC~1")
        return len(buffer.value)

    kernel32 = SimpleNamespace(GetShortPathNameW=get_short_path)

    def fake_windll(name, *, use_last_error=False):
        loaded.append((name, use_last_error))
        return kernel32

    monkeypatch.setattr(gatk, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)

    with run_temporary_directory(spaced):
        truncated = gatk._gatk_tmp_dir()
        assert "Scratch space" in truncated
        shutil.rmtree(truncated)

        outcome["mode"] = "ok"
        shortened = gatk._gatk_tmp_dir()
        assert "SCRATC~1" in shortened
        shutil.rmtree(shortened.replace("SCRATC~1", "Scratch space"))

    assert loaded == [("kernel32", True), ("kernel32", True)]
    assert get_short_path.argtypes == (
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
    )
    assert get_short_path.restype is wintypes.DWORD


def test_1727_gatk_warns_on_a_synced_system_temp_directory(tmp_path, monkeypatch):
    import tempfile

    from wgsextract_cli.commands.call.gatk import _gatk_tmp_dir
    from wgsextract_cli.core.results import CommandResult, collecting

    system_temp = tmp_path / "Dropbox"
    system_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_temp))
    result = CommandResult(command="call small")
    with collecting(result):
        created = Path(_gatk_tmp_dir())
    assert created.parent == system_temp
    assert any(
        warning.code == "cloud_synced_storage"
        and warning.details["role"] == "scratch"
        and Path(str(warning.details["path"])) == system_temp
        for warning in result.warnings
    )


def test_native_pbmm2_rejects_an_unsupported_internal_sort_override(tmp_path):
    from wgsextract_cli.commands.reads.align import AlignJob, align_pbmm2

    with (
        run_temporary_directory(tmp_path),
        pytest.raises(WGSExtractError, match="internal sorter"),
    ):
        align_pbmm2(AlignJob(gpu=False))


def _tree(folder: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(folder)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in folder.rglob("*")
    }


@needs_tools("samtools", "bcftools")
def test_tmp_dir_keeps_command_scratch_out_of_the_output(capsys, tmp_path, folders):
    """A command's own scratch (reads region's calls, made only to build a
    consensus FASTA) goes to --tmp-dir: the output holds only kept files."""
    rng = random.Random(3)
    chrm = "".join(rng.choices("ACGT", k=2_000))
    ref = _fast_write_fasta(tmp_path / "ref.fa", {"chrM": chrm})
    reads = [f"r{i}\t0\tchrM\t{s + 1}\t60\t100M\t*\t0\t0\t{chrm[s : s + 100]}\t{'I' * 100}"
             for i, s in enumerate(range(0, 1_900, 20))]  # fmt: skip
    (tmp_path / "in").mkdir()
    bam = _fast_sam_to_bam(
        ["@SQ\tSN:chrM\tLN:2000", *reads], tmp_path / "in" / "sample.bam"
    )
    output, scratch = folders
    with _files_seen_under(scratch, output) as seen:
        result = _reads(capsys, "region", "--input", bam, "--ref", str(ref),
                             "--target", "mt", "--formats", "fasta",
                             "--outdir", str(output), "--tmp-dir", str(scratch))  # fmt: skip
    assert result["status"] == "ok", result["error"]
    assert any(name.endswith("calls.vcf.gz") for name in seen[scratch])
    assert not any("calls.vcf" in name for name in seen[output])
    assert sorted(p.name for p in output.iterdir()) == [
        "manifests",
        "sample_MT.fasta",
    ]
    assert (output / "manifests" / "sample_MT.fasta.manifest.json").is_file()
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("cross_volume", [False, True], ids=["rename", "copy"])
def test_move_file_publishes_from_a_tmp_dir_on_another_volume(
    tmp_path, monkeypatch, cross_volume
):
    from wgsextract_cli.core import temp_directory

    work, output = tmp_path / "work", tmp_path / "out"
    work.mkdir()
    output.mkdir()
    (work / "result.vcf.gz").write_bytes(b"new")
    modified = 1_700_000_000_000_000_000
    os.utime(work / "result.vcf.gz", ns=(modified, modified))
    (output / "result.vcf.gz").write_bytes(b"previous")
    if cross_volume:
        real = os.replace

        def across(source, destination):
            # OS boundary: Windows' ERROR_NOT_SAME_DEVICE (17) maps to EXDEV.
            if Path(source).parent != Path(destination).parent:
                raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), 17)
            real(source, destination)

        monkeypatch.setattr(temp_directory.os, "replace", across)
    temp_directory.move_file(work / "result.vcf.gz", output / "result.vcf.gz")
    assert (output / "result.vcf.gz").read_bytes() == b"new"
    assert (output / "result.vcf.gz").stat().st_mtime_ns == modified
    assert list(work.iterdir()) == []
    assert [p.name for p in output.iterdir()] == ["result.vcf.gz"]


@pytest.mark.parametrize("cross_volume", [False, True], ids=["link", "copy"])
def test_link_new_file_publishes_once_from_a_tmp_dir_on_another_volume(
    tmp_path, monkeypatch, cross_volume
):
    from wgsextract_cli.core import temp_directory

    work, output = tmp_path / "work", tmp_path / "out"
    work.mkdir()
    output.mkdir()
    (work / "report.html").write_bytes(b"new")
    modified = 1_700_000_000_000_000_000
    os.utime(work / "report.html", ns=(modified, modified))
    if cross_volume:
        real = os.link

        def across(source, destination):
            # OS boundary: Windows' ERROR_NOT_SAME_DEVICE (17) maps to EXDEV.
            if Path(source).parent != Path(destination).parent:
                raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), 17)
            real(source, destination)

        monkeypatch.setattr(temp_directory.os, "link", across)
    temp_directory.link_new_file(work / "report.html", output / "report.html")
    assert (output / "report.html").read_bytes() == b"new"
    assert (output / "report.html").stat().st_mtime_ns == modified
    (work / "report.html").unlink()  # a hard link shares the published file
    (work / "report.html").write_bytes(b"newer")
    with pytest.raises(FileExistsError):
        temp_directory.link_new_file(work / "report.html", output / "report.html")
    assert (output / "report.html").read_bytes() == b"new"
    assert _visible(output) == ["report.html"]


def _visible(folder: Path) -> list[str]:
    # macOS keeps ._ metadata files on exFAT; publication locks stay, hidden.
    return sorted(
        p.name
        for p in folder.iterdir()
        if not p.name.startswith(("._", ".wgse_publish-"))
    )


@pytest.mark.parametrize(
    "refusal",
    [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV],
    ids=["EPERM", "ENOTSUP", "EOPNOTSUPP", "tmp-dir-on-another-volume"],
)
def test_1241_link_new_file_publishes_once_without_hard_links(
    tmp_path, monkeypatch, refusal
):
    """#1241: on exFAT, FAT32 and some SMB shares link() is refused, so
    `qc multiqc` failed with "Operation not supported"."""
    from wgsextract_cli.core import temp_directory

    work, output = tmp_path / "work", tmp_path / "out"
    work.mkdir()
    output.mkdir()
    (work / "report.html").write_bytes(b"new")
    modified = 1_700_000_000_000_000_000
    os.utime(work / "report.html", ns=(modified, modified))

    def no_hard_links(source, destination):
        # OS boundary: a volume without hard links; from a --tmp-dir on
        # another volume, link() is refused as cross-device first.
        if refusal == errno.EXDEV and Path(source).parent != Path(destination).parent:
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), str(source))
        code = errno.ENOTSUP if refusal == errno.EXDEV else refusal
        raise OSError(code, os.strerror(code), str(source))

    monkeypatch.setattr(os, "link", no_hard_links)
    temp_directory.link_new_file(work / "report.html", output / "report.html")
    assert (output / "report.html").read_bytes() == b"new"
    assert (output / "report.html").stat().st_mtime_ns == modified
    (work / "report.html").write_bytes(b"newer")
    with pytest.raises(FileExistsError):
        temp_directory.link_new_file(work / "report.html", output / "report.html")
    assert (output / "report.html").read_bytes() == b"new"
    assert not [p for p in output.iterdir() if p.name.endswith(".partial")]
    assert _visible(output) == ["report.html"]


@pytest.mark.parametrize("tmp_dir_elsewhere", [False, True], ids=["same", "across"])
def test_1241_link_new_file_publishes_once_on_a_real_exfat_volume(
    tmp_path, exfat_volume, tmp_dir_elsewhere
):
    """#1241, on a real exFAT volume rather than a refused link() call."""
    from wgsextract_cli.core import temp_directory

    work = tmp_path / "work" if tmp_dir_elsewhere else exfat_volume / "work"
    output = exfat_volume / "out"
    work.mkdir()
    output.mkdir()
    (work / "report.html").write_bytes(b"new")
    temp_directory.link_new_file(work / "report.html", output / "report.html")
    (work / "report.html").write_bytes(b"newer")
    with pytest.raises(FileExistsError):
        temp_directory.link_new_file(work / "report.html", output / "report.html")
    assert (output / "report.html").read_bytes() == b"new"
    assert _visible(output) == ["report.html"]


def _while_renaming(
    monkeypatch, other_run: Callable[[], None]
) -> tuple[list[BaseException], list[threading.Thread]]:
    """Start ``other_run`` in another thread just before the next rename()
    into place and wait until it either contends on the publication lock or
    finishes without contention, then complete the rename; returns the
    errors it raised and the thread to join."""
    from wgsextract_cli.core import temp_directory

    real_rename = os.rename
    errors: list[BaseException] = []
    threads: list[threading.Thread] = []
    contended_or_done = threading.Event()
    other: threading.Thread | None = None

    def observe_lock(real_lock: Callable[..., object]) -> Callable[..., object]:
        def wrapped(*args: object, **kwargs: object) -> object:
            try:
                return real_lock(*args, **kwargs)
            except OSError as error:
                if threading.current_thread() is other and error.errno in {
                    errno.EAGAIN,
                    errno.EACCES,
                }:
                    contended_or_done.set()
                raise

        return wrapped

    if sys.platform == "win32":
        import _winapi

        # Transient publication guards contend on exclusive Windows handles.
        monkeypatch.setattr(_winapi, "CreateFile", observe_lock(_winapi.CreateFile))
    else:
        import fcntl

        monkeypatch.setattr(fcntl, "flock", observe_lock(fcntl.flock))

    def run() -> None:
        try:
            other_run()
        except BaseException as error:
            errors.append(error)
        finally:
            contended_or_done.set()

    def rename(source, destination) -> None:
        nonlocal other
        monkeypatch.setattr(temp_directory.os, "rename", real_rename)
        other = threading.Thread(target=run)
        threads.append(other)
        other.start()
        assert contended_or_done.wait(timeout=10), (
            "competing publication thread did not reach lock acquisition or finish"
        )
        real_rename(source, destination)

    monkeypatch.setattr(temp_directory.os, "rename", rename)
    return errors, threads


def test_1241_link_new_file_fallback_does_not_overwrite_a_concurrent_link(
    tmp_path, monkeypatch
):
    """PR #1320 review: one run's source can't be hard-linked (EMLINK), so
    it publishes by check-then-rename; another run's link landing between
    the check and the rename was silently replaced while both succeeded."""
    from wgsextract_cli.core import temp_directory

    ours, theirs, report = tmp_path / "ours", tmp_path / "theirs", tmp_path / "r"
    ours.write_text("ours", encoding="utf-8")
    theirs.write_text("theirs", encoding="utf-8")
    real = os.link

    def too_many_links(source, destination):
        # OS boundary: only our source has reached the volume's link limit.
        if Path(source) == ours:
            raise OSError(errno.EMLINK, os.strerror(errno.EMLINK), str(source))
        real(source, destination)

    monkeypatch.setattr(temp_directory.os, "link", too_many_links)
    errors, threads = _while_renaming(
        monkeypatch, lambda: temp_directory.link_new_file(theirs, report)
    )
    temp_directory.link_new_file(ours, report)
    threads[0].join(timeout=10)
    assert not threads[0].is_alive()
    assert report.read_text(encoding="utf-8") == "ours"
    assert [type(e) for e in errors] == [FileExistsError]


def test_1241_force_replacement_is_not_lost_to_a_concurrent_fallback(
    tmp_path, monkeypatch
):
    """PR #1320 review: `qc multiqc --force` replacing the report between
    another run's check and rename on exFAT had its report silently
    replaced, though it reported success."""
    from wgsextract_cli.core import temp_directory

    ours, theirs, report = tmp_path / "ours", tmp_path / "theirs", tmp_path / "r"
    ours.write_text("ours", encoding="utf-8")
    theirs.write_text("forced", encoding="utf-8")

    def no_hard_links(source, destination):
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP), str(source))

    monkeypatch.setattr(temp_directory.os, "link", no_hard_links)
    errors, threads = _while_renaming(
        monkeypatch,
        lambda: temp_directory.move_file(theirs, report, locked=True),
    )
    temp_directory.link_new_file(ours, report)
    threads[0].join(timeout=10)
    assert not threads[0].is_alive()
    assert errors == []
    assert report.read_text(encoding="utf-8") == "forced"


@needs_tools("bcftools")
def test_compare_1697_reaps_readers_before_cleanup(tmp_path, monkeypatch):
    a, b = (tmp_path / name for name in ("a.vcf", "b.vcf"))
    for path, ref in ((a, "A"), (b, "T")):
        path.write_text(
            "##fileformat=VCFv4.2\n##reference=GRCh38\n##contig=<ID=chr1,length=80>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tNA\n"
            f"chr1\t10\t.\t{ref}\tG\t.\tPASS\t.\tGT\t0/1\n"
            "chr1\t20\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
            encoding="utf-8",
        )
    outdir = tmp_path / "comparison"
    timed_out = tmp_path / "reader-timed-out"
    slow_reader = (
        "import os, sys, threading; from pathlib import Path; "
        "threading.Timer(20, lambda: (Path(sys.argv[2]).touch(), os._exit(99))).start(); "
        "sys.stderr.buffer.write(b'x' * 131072); sys.stderr.flush(); "
        "sys.stdout.write(sys.argv[1]); sys.stdout.flush()"
    )
    readers = []
    locked_files = []
    with ExitStack() as inherited_handles:

        def slow_view(command, *, stdout, stderr):
            if Path(command[-1]).name != "normalized.bcf":
                return popen(command, stdout=stdout, stderr=stderr)
            if stderr != subprocess.PIPE:
                # Model a Windows stderr handle that still blocks work-dir deletion.
                inherited_handles.callback(os.close, os.dup(stderr.fileno()))
                locked_files.append(Path(stderr.name))
            vcf = run_command(command, capture_output=True).stdout
            # Pixi can stay between bcftools and its pipes as a launcher.
            launcher = "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"
            child = [sys.executable, "-c", slow_reader, vcf, str(timed_out)]
            reader = popen(
                [sys.executable, "-c", launcher, *child], stdout=stdout, stderr=stderr
            )
            readers.append(reader)
            return reader

        @contextmanager
        def checked_cleanup(*args, **kwargs):
            with scratch_directory(*args, **kwargs) as work:
                try:
                    yield work
                finally:
                    blocked = any(path.is_relative_to(work) for path in locked_files)
                    inherited_handles.close()
                    assert not blocked
                    assert not timed_out.exists()
                    assert len(readers) == 2
                    for reader in readers:
                        assert reader.returncode not in (None, 0, 99)
                        assert reader.stdout.closed and reader.stderr.closed

        monkeypatch.setattr(compare_inputs, "popen", slow_view)
        monkeypatch.setattr(compare, "scratch_directory", checked_cleanup)
        result = api.vcf.compare(
            api.VcfCompareParams(callset=(f"a={a}", f"b={b}"), outdir=outdir),
            check=False,
        )

    assert result.exit_code == 2
    assert "Conflicting REF bases at chr1:10" in result.error.message
    assert not list(outdir.glob(".wgse_compare_*"))
