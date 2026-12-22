import gzip
import hashlib
import logging
import os
import random
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta, write_read_pairs
from tests.http_server import serving
from tests.prepared_data import (
    cacheable_tool,
    copy_prepared,
    prepared_files,
    sparse_truncate,
)
from tests.test_native_aligners import _copy_reference_index
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vcf_pipeline_helpers import (
    install_cached_build_parser,
)
from wgsextract_cli.commands.alignment import short_reads
from wgsextract_cli.commands.reads import align
from wgsextract_cli.core import bwa_mem2, dependency_checks, process_registry
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.alignment.read_counts import fastq_input_reads
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.warnings import warn_alignment_sort_space

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _install_cached_mem2_index(monkeypatch: pytest.MonkeyPatch) -> None:
    real_mem2 = shutil.which("bwa-mem2")
    if real_mem2 is None or not cacheable_tool(real_mem2):
        return
    resolved_mem2 = Path(real_mem2).resolve()
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        command: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd = [os.fspath(part) for part in command]
        env = kwargs.get("env")
        cwd = kwargs.get("cwd")
        if (
            len(cmd) == 5
            and cmd[1] == "index"
            and cmd[2] == "-p"
            and kwargs.get("stdin") in (None, subprocess.DEVNULL)
        ):
            effective_env = env if isinstance(env, Mapping) else os.environ
            exe = cmd[0]
            candidate = (
                shutil.which(exe, path=effective_env.get("PATH"))
                if not os.path.isabs(exe) and os.sep not in exe and "/" not in exe
                else exe
            )
            current_mem2 = shutil.which("bwa-mem2")
            try:
                matches_real = bool(
                    candidate
                    and current_mem2
                    and Path(candidate).resolve() == resolved_mem2
                    and Path(current_mem2).resolve() == resolved_mem2
                )
            except OSError:
                matches_real = False
            if matches_real:
                base = Path(cwd) if cwd is not None else Path.cwd()
                prefix = Path(cmd[3]) if os.path.isabs(cmd[3]) else base / cmd[3]
                fasta = Path(cmd[4]) if os.path.isabs(cmd[4]) else base / cmd[4]
                if fasta.is_file():
                    _copy_reference_index(
                        prefix, fasta.read_bytes(), "bwa-mem2", bwa_mem2.INDEX_SUFFIXES
                    )
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"), "", text=text, fallback_stream=None
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"), "", text=text, fallback_stream=None
                    )
                    return _CompletedProcess(
                        cmd,
                        0,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(self, name, command, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def upstream_aligners(monkeypatch: pytest.MonkeyPatch) -> None:
    # This module checks upstream @PG records and memory budgets; MEM3 replacements
    # have their own selection and budget regressions in test_native_aligners*.
    monkeypatch.setitem(settings, "native_aligners", "off")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)
    install_cached_build_parser(monkeypatch)


GB = 1024**3


def _reference(tmp_path, bases=1000, index=False):
    # These tests read reference metadata, not sequence. Model large genomes in
    # the .fai without allocating or writing gigabytes of dummy bases.
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nA\n", encoding="utf-8")
    (tmp_path / "ref.fa.fai").write_text(
        f"chr1\t{bases}\t6\t{bases}\t{bases + 1}\n", encoding="utf-8"
    )
    if index:
        for suffix in bwa_mem2.INDEX_SUFFIXES:
            (tmp_path / f"ref.fa{suffix}").write_text("x", encoding="utf-8")
    return str(ref)


def _genome(tmp_path, pairs=200):
    """A 20 kb chr1 with ``pairs`` 100 bp read pairs from it."""
    rng = random.Random(7)
    genome = "".join(rng.choice("ACGT") for _ in range(20_000))
    (tmp_path / "ref").mkdir()
    ref = write_fasta(tmp_path / "ref" / "ref.fa", {"chr1": genome})
    r1, r2 = tmp_path / "reads_R1.fq", tmp_path / "reads_R2.fq"
    starts = [rng.randrange(0, len(genome) - 400) for _ in range(pairs)]
    write_read_pairs(genome, r1, r2, starts, frag=400)
    return str(ref), str(r1), str(r2)


def _prepared_genome(tmp_path, pairs=200, *, index_bwa=False, index_mem2=False):
    """Reuse immutable ``_genome`` FASTQ pairs and requested real indexes while
    giving each test its own writable reference directory."""
    samtools = shutil.which("samtools")
    if samtools is None or not cacheable_tool(samtools):
        ref, r1, r2 = _genome(tmp_path, pairs=pairs)
        fasta = Path(ref)
        content = fasta.read_bytes()
        if index_bwa:
            _copy_reference_index(fasta, content, "bwa", bwa_index.INDEX_SUFFIXES)
        if index_mem2:
            _copy_reference_index(fasta, content, "bwa-mem2", bwa_mem2.INDEX_SUFFIXES)
        return ref, r1, r2

    def build(root: Path) -> None:
        staging = root / "_build"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        ref, r1, r2 = _genome(staging, pairs=pairs)
        shutil.move(ref, root / "ref.fa")
        shutil.move(ref + ".fai", root / "ref.fa.fai")
        shutil.move(r1, root / "reads_R1.fq")
        shutil.move(r2, root / "reads_R2.fq")
        shutil.rmtree(staging)

    key = f"bwa-mem2-genome:{pairs}".encode()
    names = ("ref.fa", "ref.fa.fai", "reads_R1.fq", "reads_R2.fq")
    prepared = prepared_files(key, str(Path(samtools).resolve()), names, build)
    ref_dir = tmp_path / "ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref = ref_dir / "ref.fa"
    copy_prepared(prepared / "ref.fa", ref)
    copy_prepared(prepared / "ref.fa.fai", ref_dir / "ref.fa.fai")
    if index_bwa or index_mem2:
        content = ref.read_bytes()
        if index_bwa:
            _copy_reference_index(ref, content, "bwa", bwa_index.INDEX_SUFFIXES)
        if index_mem2:
            _copy_reference_index(ref, content, "bwa-mem2", bwa_mem2.INDEX_SUFFIXES)
    return str(ref), str(prepared / "reads_R1.fq"), str(prepared / "reads_R2.fq")


def _align(ref, r1, r2, out, *options):
    run_wgsextract(
        "reads", "align", "--r1", r1, "--r2", r2, "--ref", ref, "--outdir", str(out),
        "--threads", "2", *options,
    )  # fmt: skip
    (bam,) = out.glob("*_aligned.bam")
    return str(bam)


def _header(bam):
    return run_command(["samtools", "view", "-H", bam], capture_output=True).stdout


def _mem2_index(ref):
    """The files beside ``ref`` but its (persistent) build lock."""
    files = Path(ref).parent.glob(Path(ref).name + ".*")
    return sorted(p.name for p in files if not p.name.endswith(".lock.guard"))


@pytest.mark.parametrize(
    ("installed", "index", "memory", "expected"),
    [
        (False, True, 64 * GB, "bwa"),
        (True, True, 64 * GB, "bwa-mem2"),
        (True, True, 1 * GB, "bwa"),  # the index doesn't fit in memory
        (True, False, 64 * GB, "bwa"),  # no index: ref index sets it up
    ],
)
def test_auto_takes_bwa_mem2_when_its_index_is_there_and_fits(
    tmp_path, monkeypatch, ram, installed, index, memory, expected
):
    ref = _reference(tmp_path, bases=3_000_000_000, index=index)
    monkeypatch.setattr(
        short_reads, "get_tool_path", lambda tool: tool if installed else None
    )
    ram(128 * GB, memory)
    assert align.short_read_aligner("auto", ref) == expected
    assert align.short_read_aligner("bwa", ref) == "bwa"


@pytest.mark.parametrize(
    ("total", "available", "reads", "expected"),
    [
        (8, 7, 680_000_000, "64M"),
        (16, 9, 680_000_000, "64M"),
        (16, 9, 2_000_000, "256M"),
        (16, 14, 2_000_000, "1G"),
        (64, 50, 680_000_000, "4G"),
    ],
)
def test_bwa_auto_sort_uses_available_ram_after_mapper_and_duplicates(
    tmp_path, ram, monkeypatch, total, available, reads, expected
):
    monkeypatch.setattr(
        dependency_checks, "get_tool_version", lambda tool: "samtools 1.17"
    )
    ref = _reference(tmp_path, bases=3_099_922_541)
    ram(total * GB, available * GB)
    threads, memory = align.get_resource_defaults(4, None)
    command, sorting = align.short_read_command(
        align.AlignJob(aligner="bwa", threads=4),
        ref,
        threads=threads,
        memory=memory,
        samblaster=True,
        reads=reads,
        read_length=150,
    )
    assert command.engine == "bwa"
    assert sorting == expected


def test_bwa_auto_sort_keeps_legacy_samtools_within_open_file_limit(
    tmp_path, ram, monkeypatch
):
    from wgsextract_cli.core.alignment import samtools_commands

    ref = _reference(tmp_path, bases=3_099_922_541)
    ram(16 * GB, 9 * GB)
    monkeypatch.setattr(
        dependency_checks, "get_tool_version", lambda tool: "samtools 1.16"
    )
    monkeypatch.setattr(samtools_commands, "raise_nofile_limit", lambda: 4096)
    threads, memory = align.get_resource_defaults(4, None)
    _, sorting = align.short_read_command(
        align.AlignJob(aligner="bwa", threads=4),
        ref,
        threads=threads,
        memory=memory,
        samblaster=True,
        reads=680_000_000,
        read_length=150,
    )
    # The 70 GB pair of FASTQs can be sorted by concentrating 4 GiB in one
    # worker. Four 64 MiB buffers would exhaust the file descriptor budget.
    assert samtools_commands.samtools_sort_resources(
        threads, sorting, input_bytes=70_000_000_000
    ) == ("1", "4096M")


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize(("requested", "expected"), [("512M", "512M"), ("auto", "64M")])
def test_bwa_low_memory_keeps_user_sort_budget(
    tmp_path, ram, monkeypatch, explicit, requested, expected
):
    monkeypatch.setattr(
        dependency_checks, "get_tool_version", lambda tool: "samtools 1.17"
    )
    ref = _reference(tmp_path, bases=3_099_922_541)
    ram(16 * GB, 8 * GB)
    if not explicit:
        monkeypatch.setitem(settings, "memory_limit", requested)
    job = align.AlignJob(
        aligner="bwa", threads=4, memory=requested, memory_explicit=explicit
    )
    threads, memory = align.get_resource_defaults(4, requested)
    _, sorting = align.short_read_command(
        job,
        ref,
        threads=threads,
        memory=memory,
        samblaster=True,
        reads=680_000_000,
        read_length=150,
    )
    assert sorting == expected


@needs_tools("samtools")
def test_samtools_sort_preserves_equal_position_order_across_spills(tmp_path):
    from wgsextract_cli.core.alignment.samtools_commands import get_sam_sort_cmd

    source = tmp_path / "ties.sam"
    with source.open("w", encoding="ascii") as stream:
        stream.write("@SQ\tSN:chr1\tLN:1000\n")
        for i in range(20_000):
            stream.write(
                f"r{20_000 - i}\t0\tchr1\t{1 + i % 2}\t60\t100M\t*\t0\t0\t"
                f"{'A' * 100}\t{'I' * 100}\n"
            )

    def sorted_records(memory):
        bam = tmp_path / f"ties-{memory}.bam"
        cmd = get_sam_sort_cmd(bam, "2", memory, sam_input=True)
        run_command([*cmd, str(source)])
        return run_command(["samtools", "view", str(bam)], capture_output=True).stdout

    # The record payload alone exceeds two 1 MiB buffers. Each position
    # appears in every spill, with names in reverse rather than lexical order.
    in_memory = sorted_records("16M")
    assert len(in_memory.splitlines()) == 20_000
    assert sorted_records("1M") == in_memory


@needs_tools("bwa", "samblaster", "samtools")
def test_bwa_auto_sort_dry_run_matches_sort_and_preserves_records(tmp_path, ram):
    from dataclasses import replace

    from wgsextract_cli import api

    ref, r1, r2 = _prepared_genome(tmp_path, pairs=5000, index_bwa=True)
    params = api.ReadsAlignParams(
        r1=Path(r1),
        r2=Path(r2),
        ref=Path(ref),
        outdir=tmp_path / "out",
        aligner="bwa",
        platform="illumina",
        threads=2,
        native_aligners="off",
    )
    ram(16 * GB, 5 * GB // 2)
    dry = api.reads.align(replace(params, dry_run=True))
    assert dry.details["bwa_sort_memory"] == "64M"
    actual = api.reads.align(params)
    assert actual.provenance.params["bwa_sort_memory"] == "64M"
    (bam,) = (tmp_path / "out").glob("*_aligned.bam")
    assert " -m 64M " in _header(str(bam))
    control = _align(
        ref, r1, r2, tmp_path / "control", "--aligner", "bwa", "--memory", "128M"
    )
    assert " -m 64M " not in _header(control)
    assert (
        run_command(["samtools", "view", str(bam)], capture_output=True).stdout
        == run_command(["samtools", "view", control], capture_output=True).stdout
    )

    realign = api.ReadsRealignParams(
        input=bam,
        r1=Path(r1),
        r2=Path(r2),
        ref=Path(ref),
        outdir=tmp_path / "realigned",
        aligner="bwa",
        platform="illumina",
        threads=2,
        native_aligners="off",
    )
    preview = api.reads.realign(replace(realign, dry_run=True))
    assert (
        "Estimated BWA sort memory per thread: 64M."
        in preview.details["stage_plan"]["notes"]
    )
    rerun = api.reads.realign(realign)
    assert rerun.provenance.params["bwa_sort_memory"] == "64M"


def test_auto_memory_budget_counts_sort_threads_and_available_not_total(
    tmp_path, monkeypatch, ram
):
    ref = _reference(tmp_path, bases=3_000_000_000, index=True)
    low = bwa_mem2.mapping_memory(ref, threads="6", memory="256M")
    high = bwa_mem2.mapping_memory(ref, threads="6", memory="2G")
    assert high > low
    ram(128 * GB, low)
    monkeypatch.setattr(short_reads, "get_tool_path", lambda tool: tool)
    assert (
        align.short_read_aligner("auto", ref, threads="6", memory="256M") == "bwa-mem2"
    )
    assert align.short_read_aligner("auto", ref, threads="6", memory="2G") == "bwa-mem2"
    assert align.short_read_aligner("auto", ref, threads="48", memory="256M") == "bwa"


def _mem2_budget_between_256m_and_512m(ref, reads):
    def need(memory):
        return alignment_memory.estimate_mapping_memory(
            ref, "bwa-mem2", threads="2", memory=memory, reads=reads
        ).total

    return (need("256M") + need("512M")) // 2


def _preflight_memory_warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.getMessage().startswith("Preflight memory")
    ]


@needs_tools("bwa", "bwa-mem2", "samtools")
@pytest.mark.parametrize("requested", ["auto", "bwa-mem2"])
def test_mem2_sorts_in_256m_per_thread_and_budgets_ram_for_that(
    tmp_path, ram, caplog, requested
):
    # Enough reads to fill 256M a thread: a sort gets no more than its reads
    # can fill (#781, sort buffers samtools couldn't reserve).
    ref, r1, r2 = _prepared_genome(tmp_path, pairs=14_000, index_mem2=True)
    # Enough RAM for MEM2 sorting in 256M a thread, not in the 512M asked for:
    # auto still takes it, and neither the guard nor the preflight objects.
    ram(64 * GB, _mem2_budget_between_256m_and_512m(ref, 28_000))
    caplog.clear()
    caplog.set_level(logging.INFO)

    bam = _align(ref, r1, r2, tmp_path / "out", "--aligner", requested, "-m", "512M")

    header = _header(bam)
    assert "\tID:bwa-mem2\t" in header
    (sort,) = [line for line in header.splitlines() if "CL:samtools sort" in line]
    # contract: the sort budget is what the memory guard counted
    assert " -m 256M " in sort
    assert not _preflight_memory_warnings(caplog)


@needs_tools("bwa", "bwa-mem2", "samtools")
def test_realign_budgets_mem2_ram_for_its_256m_sort(tmp_path, ram, caplog):
    ref, r1, r2 = _prepared_genome(tmp_path, index_bwa=True, index_mem2=True)
    ram(64 * GB)
    # An explicit --memory: the default would size the real sort from the fake
    # 64 GB, more than a CI runner can allocate (#774, flaky bam_mem
    # allocation failures).
    source = _align(
        ref, r1, r2, tmp_path / "first", "--aligner", "bwa", "--memory", "256M"
    )
    ram(64 * GB, _mem2_budget_between_256m_and_512m(ref, 400))
    caplog.clear()
    caplog.set_level(logging.INFO)

    run_wgsextract(
        "reads", "realign", "--input", source, "--ref", ref, "--outdir", str(tmp_path / "out"),
        "--aligner", "bwa-mem2", "--threads", "2", "--memory", "512M",
    )  # fmt: skip

    (bam,) = (tmp_path / "out").glob("*_aligned.bam")
    assert "\tID:bwa-mem2\t" in _header(str(bam))
    assert not _preflight_memory_warnings(caplog)


@pytest.mark.parametrize(
    ("tool", "suffixes"),
    [("bwa", (".bwt", ".sa", ".pac")), ("bwa-mem2", (".0123", ".bwt.2bit.64", ".pac"))],
)
def test_mapping_estimate_uses_resident_files_and_index_length_without_fai(
    tmp_path, tool, suffixes
):
    ref = _reference(tmp_path, bases=3_000_000_000)
    sizes = [129, 513, 1025]
    for suffix, size in zip(suffixes, sizes, strict=True):
        Path(ref + suffix).write_bytes(b"x" * size)
    Path(ref + ".ann").write_text("3000000000 1 11\n", encoding="utf-8")
    before = alignment_memory.estimate_mapping_memory(
        ref, tool, threads="6", memory="0.5G"
    )
    assert before.index_resident == sum(sizes)
    Path(ref + ".fai").unlink()
    after = alignment_memory.estimate_mapping_memory(
        ref, tool, threads="6", memory="512M"
    )
    assert before == after
    Path(ref + suffixes[0]).write_bytes(b"x" * (sizes[0] + 4096))
    grown = alignment_memory.estimate_mapping_memory(
        ref, tool, threads="6", memory="512M"
    )
    assert grown.total == after.total + 4096


def test_samblaster_allowance_only_applies_when_that_stage_runs(tmp_path, ram):
    ref = _reference(tmp_path, bases=3_000_000_000, index=True)
    without = alignment_memory.estimate_mapping_memory(
        ref, "bwa-mem2", threads="2", memory="100M", samblaster=False
    )
    ram(128 * GB, without.total)
    alignment_memory.check_mapping_memory(
        ref, "bwa-mem2", threads="2", memory="100M", samblaster=False
    )
    with pytest.raises(WGSExtractError, match="input read count"):
        alignment_memory.check_mapping_memory(
            ref, "bwa-mem2", threads="2", memory="100M", samblaster=True
        )


@needs_tools("bwa", "bwa-mem2", "samtools")
@pytest.mark.parametrize("tool", ["bwa", "bwa-mem2"])
def test_low_available_memory_refuses_mem2_but_bwa_warns_and_runs(
    tmp_path, ram, caplog, tool
):
    ref, r1, r2 = _prepared_genome(tmp_path, index_bwa=(tool == "bwa"))
    before = _mem2_index(ref)
    ram(64 * GB, 1024**2)
    out = tmp_path / "out"
    # A small explicit sort: the default would size the real sort from the fake
    # 64 GB, more than a CI runner can allocate (#774, flaky bam_mem
    # allocation failures).
    options = ("--aligner", tool, "--memory", "256M")
    if tool == "bwa-mem2":
        with pytest.raises(WGSExtractError, match="--memory.*--aligner bwa"):
            _align(ref, r1, r2, out, *options)
        # Refused before building an index or writing result output.
        assert _mem2_index(ref) == before
        assert sorted(p.name for p in out.iterdir()) == [
            ".reads_aligned.bam.steps.json.lock.guard"
        ]
    else:
        bam = _align(ref, r1, r2, out, *options)
        assert "\tID:bwa\t" in _header(bam)
        assert "Continuing with bwa" in caplog.text
        assert "--memory" in caplog.text


@pytest.mark.parametrize(
    ("tool", "available_gib", "refused", "warned"),
    [
        ("bwa", 17.5, False, True),
        ("bwa", 18.5, False, False),
        ("bwa-mem2", 28, True, False),
        ("bwa-mem2", 30, False, False),
    ],
)
def test_full_human_budget_accounts_for_final_h2_paged_working_set(
    tmp_path, ram, caplog, tool, available_gib, refused, warned
):
    ref = _reference(tmp_path, bases=3_217_346_917)
    ram(64 * GB, int(available_gib * GB))
    kwargs = {
        "threads": "6",
        "memory": "256M",
        "samblaster": True,
        "reads": 679_639_896,
    }
    if refused:
        with pytest.raises(WGSExtractError, match="--aligner bwa"):
            alignment_memory.check_mapping_memory(ref, tool, **kwargs)
    else:
        alignment_memory.check_mapping_memory(ref, tool, **kwargs)
    assert ("Continuing with bwa" in caplog.text) is warned


def test_default_bwa_sort_budget_warns_below_18g_available(tmp_path, ram, caplog):
    from wgsextract_cli.core.utils import get_resource_defaults

    ref = _reference(tmp_path, bases=3_217_346_917)
    ram(32 * GB, 17 * GB)
    threads, memory = get_resource_defaults("6", None)
    alignment_memory.check_mapping_memory(
        ref, "bwa", threads=threads, memory=memory, samblaster=True
    )
    assert "Continuing with bwa" in caplog.text


def test_small_input_does_not_inherit_full_genome_transient_allowance(tmp_path, ram):
    ref = _reference(tmp_path, bases=20_000, index=True)
    ram(16 * GB, 4 * GB)
    alignment_memory.check_mapping_memory(
        ref, "bwa-mem2", threads="2", memory="100M", samblaster=True, reads=300
    )


def _bam_on(ref, path, length):
    """A sorted, indexed BAM of one read pair on ``ref``'s chr1 of ``length``
    bases."""
    seq = "ACGT" * 25
    return sam_to_bam(
        [
            f"@SQ\tSN:chr1\tLN:{length}",
            "@RG\tID:rg\tSM:s\tPL:ILLUMINA",
            f"p\t99\tchr1\t1\t60\t100M\t=\t201\t300\t{seq}\t{'I' * 100}\tRG:Z:rg",
            f"p\t147\tchr1\t201\t60\t100M\t=\t1\t-300\t{seq}\t{'I' * 100}\tRG:Z:rg",
        ],
        path,
    )


@pytest.fixture(scope="module")
def _big_bam_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("bwa-mem2-big-bam")
    return Path(_bam_on(None, root / "source.bam", 2_000_000_000))


def _copy_bam(template: Path, dest: Path) -> str:
    copy_prepared(template, dest)
    bai = Path(f"{template}.bai")
    if bai.is_file():
        copy_prepared(bai, Path(f"{dest}.bai"))
    return str(dest)


def _fastqs(folder):
    return [p for p in folder.rglob("*") if re.search(r"\.f(ast)?q(\.gz)?$", p.name)]


@needs_tools("samtools")
@pytest.mark.parametrize("reference_source", ["fasta", "library", "configured"])
def test_realign_refuses_mem2_memory_before_extracting(
    tmp_path, monkeypatch, ram, reference_source, _big_bam_template
):

    library = tmp_path / "library"
    library.mkdir()
    ref = _reference(library, bases=2_000_000_000, index=True)
    # MEM2 maps its index into RAM; a sparse one is as big without the disk.
    sparse_truncate(Path(ref + ".bwt.2bit.64"), 8 * GB)
    # A small genome the input wasn't aligned to: it would fit.
    (library / "hg19.fa").write_text(">chr2\nA\n", encoding="utf-8")
    (library / "hg19.fa.fai").write_text("chr2\t1\t6\t1\t2\n", encoding="utf-8")
    small = alignment_memory.estimate_mapping_memory(
        str(library / "hg19.fa"), "bwa-mem2", threads="6", memory="256M", reads=2
    )
    ram(64 * GB, small.total + GB)
    monkeypatch.setitem(settings, "reference_library", str(library))
    out = tmp_path / "out"
    source = _copy_bam(_big_bam_template, tmp_path / "source.bam")
    where = {"fasta": ["--ref", ref], "library": ["--ref", str(library)]}

    with pytest.raises(WGSExtractError, match="bwa-mem2 alignment is estimated") as e:
        run_wgsextract(
            "reads", "realign", "--input", source, *where.get(reference_source, []),
            "--outdir", str(out), "--aligner", "bwa-mem2",
            "--threads", "6", "--memory", "512M",
        )  # fmt: skip

    # The input's own reference was checked, with MEM2's 256M sort budget.
    needed = alignment_memory.estimate_mapping_memory(
        ref, "bwa-mem2", threads="6", memory="256M", reads=2
    )
    total = float(re.search(r"need ([\d.]+) GiB", str(e.value))[1]) * GB
    # A 512M sort budget would add 1.5 GiB over six threads.
    assert needed.total - 0.01 * GB <= total < needed.total + GB
    assert not _fastqs(tmp_path)


def test_same_reference_budget_grows_with_sampled_fastq_input(tmp_path):
    ref = _reference(tmp_path, bases=3_217_346_917)
    member = gzip.compress(b"@r\nACGT\n+\nIIII\n" * 100)
    fastq = tmp_path / "reads.fq.gz"
    fastq.write_bytes(member)
    small = alignment_memory.estimate_mapping_memory(
        ref, "bwa", reads=fastq_input_reads(fastq)
    )
    fastq.write_bytes(member * 10)
    large = alignment_memory.estimate_mapping_memory(
        ref, "bwa", reads=fastq_input_reads(fastq)
    )
    assert large.index_resident == small.index_resident
    assert large.samblaster == small.samblaster * 10
    assert large.overhead > small.overhead
    assert large.total > small.total


def test_input_count_scales_memory_auto_selection_and_sort_disk(
    tmp_path, monkeypatch, ram, caplog
):
    ref = _reference(tmp_path, bases=3_217_346_917, index=True)
    count = 679_639_896
    low = alignment_memory.estimate_mapping_memory(
        ref, "bwa-mem2", reads=count, threads="6", memory="256M"
    )
    high = alignment_memory.estimate_mapping_memory(
        ref, "bwa-mem2", reads=count * 2, threads="6", memory="256M"
    )
    assert high.samblaster == 2 * low.samblaster
    assert high.total > low.total
    ram(128 * GB, low.total)
    monkeypatch.setattr(short_reads, "get_tool_path", lambda tool: tool)
    kwargs = {"threads": "6", "memory": "256M"}
    assert align.short_read_aligner("auto", ref, reads=count, **kwargs) == "bwa-mem2"
    assert align.short_read_aligner("auto", ref, reads=count * 2, **kwargs) == "bwa"
    caplog.set_level(logging.INFO)
    warn_alignment_sort_space(tmp_path, count)
    warn_alignment_sort_space(tmp_path, count * 2)
    low_disk, high_disk = (
        float(m[1])
        for m in re.finditer(r"sort temporary disk estimate: ([\d.]+) GiB", caplog.text)
    )
    # A 30x run of this many reads spilled 74 bytes a read (47 GiB) to sort.
    assert 47 <= low_disk < 60
    assert high_disk == pytest.approx(2 * low_disk, rel=0.01)


def test_h2_read_count_calibration_is_about_18_gib_for_bwa(tmp_path):
    ref = _reference(tmp_path, bases=3_217_346_917)
    budget = alignment_memory.estimate_mapping_memory(
        ref, "bwa", reads=679_639_896, threads="6", memory="256M"
    )
    assert 18 <= budget.total / GB < 18.5
    assert budget.samblaster >= 6_015_033_344


def test_select_aligner_accepts_bwa_mem2_for_short_reads():
    args = align.AlignJob(aligner="bwa-mem2", platform="dnbseq")
    assert align.select_aligner(args) == "bwa-mem2"


def _write_dict(tmp_path, rows):
    (tmp_path / "ref.dict").write_text(
        "@HD\tVN:1.0\n"
        + "".join(f"@SQ\tSN:{n}\tLN:{ln}\tM5:{m5}\tUR:file:x\n" for n, ln, m5 in rows),
        encoding="utf-8",
    )


def test_contig_fingerprint_covers_names_lengths_and_md5s(tmp_path):
    ref = _reference(tmp_path)
    rows = [("chr1", 1000, "a" * 32), ("chr2", 500, "b" * 32)]
    _write_dict(tmp_path, rows)
    expected = "".join(f"{n}\t{ln}\t{m5}\n" for n, ln, m5 in rows)
    assert (
        bwa_mem2.contig_fingerprint(ref)
        == hashlib.sha256(expected.encode()).hexdigest()
    )

    # Same names and lengths, different sequence (e.g. a masked chrY PAR).
    _write_dict(tmp_path, [("chr1", 1000, "a" * 32), ("chr2", 500, "c" * 32)])
    assert (
        bwa_mem2.contig_fingerprint(ref)
        != hashlib.sha256(expected.encode()).hexdigest()
    )


def test_hs38dh_has_a_prebuilt_index():
    """The pinned fingerprint is hs38DH's: computed from its .dict, which is
    identical to Broad's Homo_sapiens_assembly38.dict (3366 contigs)."""
    (prebuilt,) = bwa_mem2.PREBUILT_INDEXES.values()
    assert set(prebuilt.files) == set(bwa_mem2.INDEX_SUFFIXES)
    assert all(len(sha) == 64 for _size, sha in prebuilt.files.values())


@pytest.mark.parametrize("allowance", [8, 16, 64])
def test_missing_mem2_index_checks_the_process_memory_allowance(
    tmp_path, monkeypatch, ram, allowance
):
    ref = _reference(tmp_path, bases=GB)  # 28 GiB to build
    ram(128 * GB)
    monkeypatch.setattr(alignment_memory, "total_memory", lambda: allowance * GB)
    if allowance == 64:
        bwa_mem2.check_index(ref)
    else:
        with pytest.raises(WGSExtractError, match=rf"{allowance} GB.*--aligner bwa"):
            bwa_mem2.check_index(ref)


def test_missing_index_without_memory_to_build_says_what_to_do(
    tmp_path, monkeypatch, ram
):
    ref = _reference(tmp_path, bases=3_000_000_000)
    ram(32 * GB)
    with pytest.raises(WGSExtractError, match="needs 78 GB of memory.*--aligner bwa"):
        bwa_mem2.ensure_index(ref, download=True)

    monkeypatch.setattr(
        bwa_mem2, "prebuilt_index", lambda _ref: bwa_mem2.PrebuiltIndex("x", "u", {})
    )
    with pytest.raises(WGSExtractError, match="ref index --aligner bwa-mem2"):
        bwa_mem2.ensure_index(ref, download=False)


@needs_tools("samtools", "bwa-mem2")
def test_align_indexes_a_bare_fasta_for_mem2(tmp_path, monkeypatch, ram):
    ref, r1, r2 = _prepared_genome(tmp_path)
    _install_cached_mem2_index(monkeypatch)
    ram(64 * GB)
    Path(ref + ".fai").unlink()

    bam = _align(ref, r1, r2, tmp_path / "out", "--aligner", "bwa-mem2")

    assert Path(ref + ".fai").read_text(encoding="utf-8").split("\t")[:2] == [
        "chr1",
        "20000",
    ]
    assert bwa_mem2.has_index(ref)
    assert "\tID:bwa-mem2\t" in _header(bam)


_FAKE_MEM2_INDEX = """\
import sys
assert sys.argv[1:3] == ["index", "-p"], sys.argv
for suffix in {suffixes!r}:
    open(sys.argv[3] + suffix, "w").write("index")
"""


@pytest.mark.parametrize("bases", [2**31 - 1, 2**31, 3_217_346_917])
@pytest.mark.parametrize("entry", ["build_index", "ensure_index"])
def test_large_mem2_index_can_be_built_on_every_platform(
    tmp_path, monkeypatch, ram, bases, entry
):
    ref = _reference(tmp_path, bases=bases)
    ram(128 * GB)
    # Building a human index takes an hour: a stand-in writes its files.
    fake = python_tool(
        tmp_path / "bin",
        "bwa-mem2",
        _FAKE_MEM2_INDEX.format(suffixes=list(bwa_mem2.INDEX_SUFFIXES)),
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    if sys.platform == "win32":
        # Windows starts only .exe files by bare name: launch the same stand-in.
        script = str(fake.with_suffix(".py"))
        monkeypatch.setattr(
            bwa_mem2,
            "run_command",
            lambda cmd, **kw: run_command([sys.executable, script, *cmd[1:]], **kw),
        )
    bwa_mem2.check_index(ref)
    if entry == "ensure_index":
        bwa_mem2.ensure_index(ref, download=False)
    else:
        bwa_mem2.build_index(ref)
    assert bwa_mem2.has_index(ref)
    assert not Path(ref + ".bwa-mem2.pending").exists()


@needs_tools("bwa-mem2")
@pytest.mark.parametrize("metadata", [None, "chr1\t10\t6\t60\t61\nchr2\n"])
@pytest.mark.parametrize("entry", ["build_index", "check_index", "ensure_index"])
def test_unknown_or_incomplete_length_cannot_bypass_build_memory_preflight(
    tmp_path, ram, metadata, entry
):
    ref = _reference(tmp_path)
    fai = Path(ref + ".fai")
    if metadata is None:
        fai.unlink()
    else:
        fai.write_text(metadata, encoding="utf-8")
    ram(8 * GB)
    before = _mem2_index(ref)
    with pytest.raises(WGSExtractError, match="reference length.*samtools faidx"):
        if entry == "ensure_index":
            bwa_mem2.ensure_index(ref, download=False)
        else:
            getattr(bwa_mem2, entry)(ref)
    assert _mem2_index(ref) == before


@needs_tools("bwa-mem2")
def test_ann_length_can_protect_large_build_without_a_fai(tmp_path, ram):
    ref = _reference(tmp_path, bases=3_217_346_917)
    Path(ref + ".fai").unlink()
    Path(ref + ".ann").write_text("3217346917 3366 11\n", encoding="utf-8")
    ram(8 * GB)
    with pytest.raises(WGSExtractError, match="needs.*memory"):
        bwa_mem2.ensure_index(ref, download=False)
    assert _mem2_index(ref) == ["ref.fa.ann"]


@needs_tools("samtools", "bwa-mem2")
def test_ref_index_builds_the_mem2_index(tmp_path):
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "ACGT" * 1500})
    Path(str(ref) + ".fai").unlink()

    run_wgsextract("ref", "index", "--ref", str(ref), "--aligner", "bwa-mem2")

    assert (tmp_path / "ref.fa.fai").is_file()
    assert (tmp_path / "ref.dict").is_file()
    assert bwa_mem2.has_index(str(ref))


@needs_tools("bwa-mem2")
def test_large_existing_index_remains_usable(tmp_path, ram):
    ref = _reference(tmp_path, bases=2**31, index=True)
    ram(16 * GB)
    bwa_mem2.check_index(ref)
    bwa_mem2.ensure_index(ref, download=False)
    # Kept as it is, not rebuilt.
    assert all(
        Path(ref + suffix).read_text(encoding="utf-8") == "x"
        for suffix in bwa_mem2.INDEX_SUFFIXES
    )


def test_prebuilt_index_downloads_and_is_checked(tmp_path, monkeypatch):
    ref = _reference(tmp_path, bases=3_217_346_917)
    content = {s: f"index{s}".encode() for s in bwa_mem2.INDEX_SUFFIXES}
    with serving(None, {f"ref.fa{s}": c for s, c in content.items()}) as server:
        prebuilt = bwa_mem2.PrebuiltIndex(
            "test",
            server.url_for("ref.fa"),
            {s: (len(c), hashlib.sha256(c).hexdigest()) for s, c in content.items()},
        )
        monkeypatch.setattr(bwa_mem2, "prebuilt_index", lambda _ref: prebuilt)
        server.files["ref.fa.pac"] = content[".pac"][::-1]
        with pytest.raises(WGSExtractError, match="Downloading.*pac.*failed"):
            bwa_mem2.ensure_index(ref, download=True)
        assert not (tmp_path / "ref.fa.pac").exists()

        server.files["ref.fa.pac"] = content[".pac"]
        bwa_mem2.ensure_index(ref, download=True)
    assert bwa_mem2.has_index(ref)
    assert not list(tmp_path.glob(".*.bwa-mem2-download"))


@needs_tools("bwa", "bwa-mem2", "samtools")
@pytest.mark.parametrize("memory", ["100M", "512M"])
def test_bwa_mem2_aligns_like_bwa(tmp_path, ram, memory):
    ref, r1, r2 = _prepared_genome(tmp_path, index_bwa=True, index_mem2=True)
    ram(64 * GB)
    positions = {}
    for aligner in ("bwa", "bwa-mem2"):
        bam = _align(
            ref, r1, r2, tmp_path / aligner, "--aligner", aligner, "-m", memory
        )
        assert f"ID:{aligner}\t" in _header(bam)
        reads = run_command(["samtools", "view", bam], capture_output=True)
        positions[aligner] = sorted(
            tuple(line.split("\t")[:6]) for line in reads.stdout.splitlines()
        )
    assert len(positions["bwa"]) == 400
    assert positions["bwa"] == positions["bwa-mem2"]


@needs_tools("samtools")
def test_realign_checks_the_bwa_mem2_index_before_extracting(
    tmp_path, ram, _big_bam_template
):
    # BAM holds contigs below 2**31 bases.
    ref = _reference(tmp_path, bases=2_000_000_000)
    source = _copy_bam(_big_bam_template, tmp_path / "x.bam")
    ram(32 * GB)
    with pytest.raises(WGSExtractError, match="no bwa-mem2 index"):
        run_wgsextract(
            "reads", "realign", "--input", source, "--ref", ref, "--outdir", str(tmp_path),
            "--aligner", "bwa-mem2", "--no-preflight", "--keep-fastq",
        )  # fmt: skip
    assert not _fastqs(tmp_path)
