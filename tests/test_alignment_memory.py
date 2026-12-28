import ctypes
import hashlib
import json
import random
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import htslib_helpers
from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta, write_read_pairs
from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands.alignment import common, short_reads
from wgsextract_cli.core import _windows_job, native_aligners, results
from wgsextract_cli.core import resource_estimates as resources
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.resource_policy import get_resource_defaults
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_SELF_SOURCE_DIGEST = hashlib.sha256(
    Path(__file__).read_bytes() + Path(htslib_helpers.__file__).read_bytes()
).digest()

GIB = 1024**3
MIB = 1024**2
ULTIMA_READS = 313_736_048


def _windows_commit(monkeypatch, system, job, process_available=None):
    def performance_info(pointer, size):
        if system is None:
            return 0
        info = pointer._obj
        info.PageSize = 4096
        info.CommitLimit = 64 * GIB // info.PageSize
        info.CommitTotal = (64 * GIB - system) // info.PageSize
        return 1

    def memory_status(pointer):
        if process_available is None:
            return 0
        pointer._obj.available_commit = process_available
        return 1

    api = SimpleNamespace(
        GetPerformanceInfo=performance_info, GlobalMemoryStatusEx=memory_status
    )
    monkeypatch.setattr(_windows_job, "memory_limits", lambda: job)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: api, raising=False)


@pytest.mark.parametrize("operation", ["align", "realign"])
def test_2987_cuda_preflight_reports_commit_separately_from_ram(
    tmp_path, monkeypatch, operation
):
    _windows_commit(monkeypatch, 9 * GIB, _windows_job.JobMemory(unknown=True))
    ref = tmp_path / "hs38.fa"
    Path(f"{ref}.fai").write_text("chr1\t3099922541\t0\t1\t2\n", encoding="utf-8")
    estimate = resources.estimate_resources(
        operation,
        input_paths=[],
        output_dir=str(tmp_path),
        reference=str(ref),
        aligner="bwa",
        threads="3",
        memory="149M",
        reads=100_000,
        gpu_bytes=alignment_memory.bwa_gpu_memory(str(ref), 100_000),
        available_ram=42 * GIB,
    )
    rows = {r.resource: r for r in estimate.resources}
    assert rows["memory"].status == "OK"
    assert "commit" in rows
    assert rows["commit"].status == "LOW"
    assert rows["commit"].available_bytes == 9 * GIB
    assert rows["commit"].estimated_bytes > 9_600_000_000
    assert rows["commit"].components["sort"] == rows["memory"].components["sort"]
    assert rows["commit"].components["samblaster"] > 0
    assert any("Windows job limit is unknown" in note for note in estimate.notes)


@pytest.mark.parametrize(
    ("system", "job", "expected_gpu", "budget"),
    [
        (45 * GIB, _windows_job.JobMemory(), True, None),
        (45 * GIB, _windows_job.JobMemory(unknown=True), True, None),
        (9 * GIB, _windows_job.JobMemory(unknown=True), False, 9 * GIB),
        (45 * GIB, _windows_job.JobMemory(17 * GIB, 0), True, None),
        (9 * GIB, _windows_job.JobMemory(), False, 9 * GIB),
        (
            32 * GIB,
            _windows_job.JobMemory(9 * GIB, 100 * MIB),
            False,
            9 * GIB - 100 * MIB,
        ),
        (32 * GIB, _windows_job.JobMemory(15 * GIB, 0), True, None),
        (32 * GIB, _windows_job.JobMemory(15 * GIB, GIB), False, 14 * GIB),
        (32 * GIB, _windows_job.JobMemory(process=14 * GIB), True, None),
        (32 * GIB, _windows_job.JobMemory(process=10 * GIB), False, 10 * GIB),
        (None, _windows_job.JobMemory(), False, None),
        (None, _windows_job.JobMemory(17 * GIB, 0), False, None),
    ],
    ids=[
        "ample",
        "unknown-job-ample",
        "unknown-job-short",
        "known-17g-job",
        "small-page-file",
        "job",
        "empty-job",
        "siblings",
        "per-child",
        "process-cap",
        "unknown",
        "unknown-system-known-job",
    ],
)
def test_2987_windows_bwa_plan_counts_the_whole_job_but_separate_children(
    tmp_path, monkeypatch, ram, caplog, system, job, expected_gpu, budget
):
    caplog.set_level("INFO")
    ram(64 * GIB)
    candidate = native_aligners.NativeAligner(
        "bwa", "wgse-bwa", "wgse-bwa", "wgse-bwa", "0.14.1", "0.7.19", False, True
    )
    monkeypatch.setattr(short_reads, "find_native_aligner", lambda *args: candidate)
    monkeypatch.setattr(short_reads, "on_windows_x64", lambda: True)
    _windows_commit(monkeypatch, system, job)
    ref = tmp_path / "hs38.fa"
    Path(f"{ref}.fai").write_text("chr1\t3099922541\t0\t1\t2\n", encoding="utf-8")
    plan, sorting = short_reads.short_read_command(
        common.AlignJob(aligner="bwa", threads=3, memory="149M", memory_explicit=True),
        str(ref),
        threads="3",
        memory="149M",
        samblaster=True,
        reads=100_000,
        read_length=150,
        announce=False,
    )
    assert plan.gpu is expected_gpu
    assert plan.engine == "bwa"
    assert sorting == "149M"
    if budget is not None:
        assert "using the graphics card (CUDA)" in caplog.text
        assert "raise the launcher's memory limit" in caplog.text
        assert plan.memory_decision.reason == "windows_commit_budget_cpu"
        assert plan.memory_decision.budget_bytes == budget
        assert plan.memory_decision.estimate_bytes > budget


def test_2987_windows_cpu_fallback_retains_the_commit_sort_bound(monkeypatch, ram):
    ram(64 * GIB)
    candidate = native_aligners.NativeAligner(
        "bwa", "wgse-bwa", "wgse-bwa", "wgse-bwa", "0.14.1", "0.7.19", False, True
    )
    monkeypatch.setattr(short_reads, "find_native_aligner", lambda *args: candidate)
    monkeypatch.setattr(short_reads, "on_windows_x64", lambda: True)
    _windows_commit(monkeypatch, 12 * GIB, _windows_job.JobMemory())
    plan, sorting = short_reads.short_read_command(
        common.AlignJob(aligner="bwa", threads=4),
        "",
        threads="4",
        memory="1G",
        samblaster=True,
        reads=100_000,
        read_length=150,
        announce=False,
    )
    assert not plan.gpu
    assert sorting == "256M"
    assert plan.memory_decision.sort_memory_actual == sorting


def test_2987_streaming_realign_counts_collation_beside_sort(monkeypatch, ram):
    ram(64 * GIB)
    monkeypatch.setattr(short_reads, "on_windows_x64", lambda: True)
    _windows_commit(monkeypatch, 32 * GIB, _windows_job.JobMemory(16 * GIB, GIB))
    options = {
        "threads": "3",
        "memory": "149M",
        "reads": 100_000,
        "samblaster": True,
        "platform": None,
        "read_length": 150,
        "gpu_bytes": alignment_memory.bwa_gpu_memory(None, 100_000),
    }
    assert short_reads.streaming_mapping_fits(
        "", "bwa", **options, additional_ram_bytes=64 * MIB
    )
    assert not short_reads.streaming_mapping_fits(
        "", "bwa", **options, additional_ram_bytes=GIB
    )


def test_2987_windows_commit_does_not_force_cpu_realign_to_extract(monkeypatch, ram):
    ram(64 * GIB)
    monkeypatch.setattr(short_reads, "on_windows_x64", lambda: True)
    _windows_commit(monkeypatch, 42 * GIB, _windows_job.JobMemory(7 * GIB, 0))
    assert short_reads.streaming_mapping_fits(
        "",
        "bwa",
        threads="1",
        memory="149M",
        samblaster=True,
        reads=100_000,
        platform="illumina",
        read_length=150,
        additional_ram_bytes=64 * MIB,
    )


def test_2987_windows_process_available_commit_still_bounds_cuda(monkeypatch):
    _windows_commit(monkeypatch, 42 * GIB, _windows_job.JobMemory(), 8 * GIB)
    limits = alignment_memory.windows_commit_limits()
    gpu = alignment_memory.bwa_gpu_memory(None, 100_000)
    mapping = alignment_memory.estimate_mapping_memory(
        None, "bwa", threads="3", memory="149M", reads=100_000, gpu_bytes=gpu
    )
    assert limits.budget(mapping.bwa_commit(gpu)).short


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows job objects")
@pytest.mark.parametrize("silent", [False, True], ids=["desktop", "uv"])
def test_2987_uncapped_launcher_cannot_hide_an_outer_job_limit(silent):
    # Isolate the job memberships: the runner must not inherit this cap.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import ctypes
import json
import subprocess
import sys
from collections.abc import Callable
from wgsextract_cli.core import _windows_job as jobs
from wgsextract_cli.core.alignment.memory import WindowsCommitLimits, windows_commit_limits

def join(flags):
    job = jobs._create(None, None)
    limits = jobs._ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = flags
    if flags & 0x200:
        limits.JobMemoryLimit = 1024**3
        limits.ProcessMemoryLimit = 768 * 1024**2
    if not jobs._set_info(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not jobs._assign(job, -1):
        raise ctypes.WinError(ctypes.get_last_error())

join(0x300)
outer = jobs.memory_limits()
if sys.argv[1] == "uv":
    join(0x3000)
    inner = windows_commit_limits()
else:
    command = [
        sys.executable, "-c",
        "import json, sys; sys.stdin.buffer.read(1); "
        "from wgsextract_cli.core.alignment.memory import windows_commit_limits; "
        "print(json.dumps(windows_commit_limits()))",
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        job = jobs.WindowsJob(int(proc._handle))
        try:
            output, _ = proc.communicate(b"x", timeout=20)
            inner = WindowsCommitLimits(*json.loads(output))
        finally:
            job.close()
print(json.dumps([outer.remaining, outer.process, inner.shared, inner.process, inner.job_unknown]))
""",
            "uv" if silent else "desktop",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    remaining, process, nested, nested_process, unknown = json.loads(result.stdout)
    assert 0 < remaining < GIB
    assert process == 768 * MIB
    assert 0 < nested < GIB
    if silent:
        assert 0 < nested_process <= process
    else:
        assert unknown


@pytest.mark.parametrize(("total_gib", "expected"), [(16, "682M"), (32, "1G")])
def test_1232_resource_defaults_accept_auto(ram, total_gib, expected):
    ram(total_gib * GIB)
    threads, memory = get_resource_defaults(
        "auto", "auto", lambda: SimpleNamespace(threads=6)
    )
    assert threads == "6"
    assert memory == expected


def test_stream_collation_can_make_an_otherwise_fitting_mem2_pipeline_unsafe(
    tmp_path,
    monkeypatch,
):
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nA\n", encoding="utf-8")
    Path(str(ref) + ".fai").write_text("chr1\t1000000\t0\t1\t2\n", encoding="utf-8")
    options = {"threads": "2", "memory": "100M", "reads": 10000, "samblaster": True}
    baseline = alignment_memory.estimate_mapping_memory(str(ref), "bwa-mem2", **options)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: baseline.total)
    alignment_memory.check_mapping_memory(str(ref), "bwa-mem2", **options)
    with pytest.raises(WGSExtractError, match="collation"):
        alignment_memory.check_mapping_memory(
            str(ref),
            "bwa-mem2",
            additional_ram_bytes=100 * 1024**2,
            **options,
        )
    estimate = resources.estimate_resources(
        "realign",
        input_paths=[],
        output_dir=str(tmp_path),
        reference=str(ref),
        aligner="bwa-mem2",
        additional_ram_bytes=100 * 1024**2,
        **options,
    )
    assert estimate.resources[0].status == "LOW"
    assert estimate.resources[0].components["collation"] == 100 * 1024**2


@pytest.mark.parametrize(
    ("threads", "bwa_peak", "unit_peak", "status"),
    [("2", 9.179, 10.639, "OK"), ("4", 14.695, 16, "LOW")],
)
def test_ultima_preflight_covers_measured_hg008_memory(
    tmp_path, monkeypatch, caplog, threads, bwa_peak, unit_peak, status
):
    ref = tmp_path / "hs38DH.fa"
    ref.write_text(">chr1\nA\n", encoding="utf-8")
    Path(str(ref) + ".fai").write_text("chr1\t3217346917\t0\t1\t2\n", encoding="utf-8")
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 16 * GIB)
    estimate = resources.estimate_resources(
        "realign",
        input_paths=[],
        output_dir=str(tmp_path),
        reference=str(ref),
        aligner="bwa",
        threads=threads,
        memory="256M",
        reads=ULTIMA_READS,
        platform="ultima",
        samblaster=False,
    )
    ram = estimate.resources[0]
    assert (
        ram.components["index_resident"] + ram.components["working"] >= bwa_peak * GIB
    )
    assert ram.estimated_bytes >= unit_peak * GIB
    assert ram.status == status
    alignment_memory.check_mapping_memory(
        str(ref),
        "bwa",
        threads=threads,
        memory="256M",
        reads=ULTIMA_READS,
        platform="ultima",
        samblaster=False,
    )
    if status == "LOW":
        assert "requested settings are unchanged" in caplog.text
        assert "--threads 3" in caplog.text
        assert "--threads 3 --memory 256M" in caplog.text
        assert "Continuing with bwa" in caplog.text
    else:
        assert "Continuing with bwa" not in caplog.text


def test_read_length_and_batch_size_scale_bwa_but_leave_mem2_calibration_unchanged():
    options = {
        "threads": "4",
        "samblaster": False,
        "reads": ULTIMA_READS,
        "platform": "ultima",
    }
    normal = alignment_memory.estimate_mapping_memory(None, "bwa", **options)
    longer = alignment_memory.estimate_mapping_memory(
        None, "bwa", read_length=450, **options
    )
    sampled = alignment_memory.estimate_mapping_memory(
        None, "bwa", read_length=291, **options
    )
    tiny = alignment_memory.estimate_mapping_memory(
        None, "bwa", **{**options, "reads": 6676}, read_length=87
    )
    assert longer.working > normal.working >= sampled.working > tiny.working
    assert sampled.index_resident + sampled.working > 14.695 * GIB
    legacy = alignment_memory.estimate_mapping_memory(None, "bwa-mem2", threads="4")
    assert (
        alignment_memory.estimate_mapping_memory(
            None, "bwa-mem2", threads="4", read_length=450, platform="ultima"
        )
        == legacy
    )


@pytest.mark.parametrize("read_length", [0, -1, float("nan"), float("inf")])
def test_invalid_read_lengths_fail_instead_of_reporting_false_safe(read_length):
    with pytest.raises(ValueError, match="read_length"):
        alignment_memory.estimate_mapping_memory(
            None, "bwa", platform="ultima", read_length=read_length
        )


@pytest.mark.parametrize(
    ("host_available", "child_limit", "child_current", "child_cache", "expected"),
    [
        (64, "max", 0, 0, 11),
        (7, "max", 0, 0, 7),
        (64, "8", 7, 6, 7),
        (64, "8", 9, 0, 0),
    ],
)
def test_available_ram_honors_cgroup_ancestors_and_reclaimable_file_cache(
    tmp_path,
    monkeypatch,
    host_available,
    child_limit,
    child_current,
    child_cache,
    expected,
):
    membership = tmp_path / "membership"
    membership.write_text("0::/parent/child\n", encoding="utf-8")
    root = tmp_path / "cgroup"
    child = root / "parent" / "child"
    child.mkdir(parents=True)
    for group, limit, current, cache in [
        (root, "max", 0, 0),
        (child.parent, str(16 * GIB), 6 * GIB, GIB),
        (
            child,
            child_limit if child_limit == "max" else str(int(child_limit) * GIB),
            child_current * GIB,
            child_cache * GIB,
        ),
    ]:
        (group / "memory.max").write_text(limit, encoding="utf-8")
        (group / "memory.current").write_text(str(current), encoding="utf-8")
        (group / "memory.stat").write_text(f"inactive_file {cache}\n", encoding="utf-8")
    budget = alignment_memory._cgroup_available_memory(membership, root)
    monkeypatch.setattr(alignment_memory, "_cgroup_available_memory", lambda: budget)
    monkeypatch.setattr(
        alignment_memory.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(available=host_available * GIB),
    )
    assert alignment_memory.available_memory() == expected * GIB


def test_parent_relative_membership_retains_readable_mounted_root_limit(tmp_path):
    membership = tmp_path / "membership"
    membership.write_text("0::/../../outside\n", encoding="utf-8")
    (tmp_path / "memory.max").write_text(str(16 * GIB), encoding="utf-8")
    (tmp_path / "memory.current").write_text(str(4 * GIB), encoding="utf-8")
    assert alignment_memory._cgroup_available_memory(membership, tmp_path) == 12 * GIB


def test_subtree_mount_offset_retains_tighter_descendant_limit(tmp_path):
    root = tmp_path / "mounted cgroup"
    worker = root / "worker"
    worker.mkdir(parents=True)
    membership = tmp_path / "membership"
    membership.write_text("0::/host/container/worker\n", encoding="utf-8")
    mountinfo = tmp_path / "mountinfo"
    point = str(root).replace("\\", r"\134").replace(" ", r"\040")
    mountinfo.write_text(
        f"31 22 0:28 /host/container {point} rw - cgroup2 cgroup rw\n", encoding="utf-8"
    )
    for group, limit, current in [(root, 16, 4), (worker, 4, 1)]:
        (group / "memory.max").write_text(str(limit * GIB), encoding="utf-8")
        (group / "memory.current").write_text(str(current * GIB), encoding="utf-8")
    assert (
        alignment_memory._cgroup_available_memory(membership, root, mountinfo)
        == 3 * GIB
    )


def test_namespaced_cgroup_root_and_unavailable_limits(tmp_path):
    membership = tmp_path / "membership"
    membership.write_text("0::/host/path/not/mounted\n", encoding="utf-8")
    (tmp_path / "memory.max").write_text(str(16 * GIB), encoding="utf-8")
    (tmp_path / "memory.current").write_text(str(4 * GIB), encoding="utf-8")
    assert alignment_memory._cgroup_available_memory(membership, tmp_path) == 12 * GIB
    (tmp_path / "memory.max").write_text("max", encoding="utf-8")
    assert alignment_memory._cgroup_available_memory(membership, tmp_path) is None
    assert (
        alignment_memory._cgroup_available_memory(tmp_path / "missing", tmp_path)
        is None
    )


def _hs38(tmp_path: Path) -> str:
    ref = tmp_path / "hs38.fa"
    ref.write_text(">chr1\nA\n", encoding="utf-8")
    Path(str(ref) + ".fai").write_text("chr1\t3099922541\t0\t1\t2\n", encoding="utf-8")
    return str(ref)


@pytest.mark.parametrize(
    ("preset", "build_peak"),
    [("map-ont", 11.17), ("map-hifi", 11.11), ("lr:hq", 11.11), ("map-pb", 8.62),
     ("sr", 11.31), (None, 11.31)],
)  # fmt: skip
def test_minimap2_estimate_covers_measured_hs38_peaks(tmp_path, preset, build_peak):
    """#428: minimap2 2.31 builds the hs38 index in memory on every run."""
    estimate = alignment_memory.estimate_mapping_memory(
        _hs38(tmp_path), "minimap2", threads="4", memory="512M",
        samblaster=False, preset=preset,
    )  # fmt: skip
    assert estimate.index_resident + estimate.working >= build_peak * GIB
    if preset == "map-ont":
        # 40k HG002 ONT reads mapped at -t 4 peaked at 10.93 GiB; the #299
        # chr20 realign at --threads 4 --memory 512M at 14.8 GB.
        assert estimate.index_resident + estimate.working >= 10.93 * GIB
        assert estimate.total >= 14.8e9


def test_minimap2_preflight_suggests_settings_that_fit_a_14g_cgroup(
    tmp_path, monkeypatch
):
    """#428: the #299 ONT realign at --threads 4 and default --memory was
    OOM-killed in a 14 GiB cgroup with no warning beforehand."""
    ref = _hs38(tmp_path)
    options = {"samblaster": False, "preset": "map-ont"}
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 14 * GIB)
    result = results.CommandResult("align")
    with results.collecting(result):
        alignment_memory.check_mapping_memory(
            ref, "minimap2", threads="4", memory="1G", **options
        )
    [warning] = result.warnings
    assert warning.code == "alignment_memory"
    assert warning.details["available_gib"] == 14
    assert warning.details["estimated_gib"] > 14
    threads = warning.details["suggested_threads"]
    memory = warning.details["suggested_memory"]
    assert f"--threads {threads} --memory {memory}" in warning.message
    fitted = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", threads=str(threads), memory=str(memory), **options
    )
    assert fitted.total <= 14 * GIB

    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 10 * GIB)
    result = results.CommandResult("align")
    with results.collecting(result):
        alignment_memory.check_mapping_memory(
            ref, "minimap2", threads="4", memory="1G", **options
        )
    [warning] = result.warnings
    assert warning.details["suggested_threads"] is None
    assert "Even one thread exceeds" in warning.message


# #475: whole-genome HG002 ONT, PAO83395.pass.cram (103.7 GB, 20 kb mean).
ONT_CRAM_BYTES = 103_693_962_633


@pytest.mark.parametrize(
    ("threads", "memory", "measured"),
    # Peak RSS summed over the pipeline's processes, in a full 15.5 GiB cgroup:
    # minimap2 12.6, samtools sort 2.1 / 1.3, samtools fastq 0.5 / 1.0 GiB.
    [("5", "256M", 15.46), ("4", "192M", 15.26)],
)
def test_whole_genome_ont_estimate_covers_the_measured_peaks(
    tmp_path, monkeypatch, threads, memory, measured
):
    """#475: -t 5 -m 256M was estimated at 13.85 GiB, reported to fit 15.46
    GiB, and was OOM-killed after 5 hours."""
    ref = _hs38(tmp_path)
    options = {"samblaster": False, "preset": "map-ont"}
    estimate = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", threads=threads, memory=memory,
        input_bytes=ONT_CRAM_BYTES, **options,
    )  # fmt: skip
    assert estimate.total > measured * GIB * 1.05

    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 15.46 * GIB)
    result = results.CommandResult("realign")
    with results.collecting(result):
        alignment_memory.check_mapping_memory(
            ref, "minimap2", threads=threads, memory=memory,
            input_bytes=ONT_CRAM_BYTES, **options,
        )  # fmt: skip
    [warning] = result.warnings
    assert warning.code == "alignment_memory"
    suggested = (
        str(warning.details["suggested_threads"]),
        str(warning.details["suggested_memory"]),
    )
    assert int(suggested[0]) < int(threads)
    fitted = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", threads=suggested[0], memory=suggested[1],
        input_bytes=ONT_CRAM_BYTES, **options,
    )  # fmt: skip
    assert fitted.total <= 15.46 * GIB


def test_longer_reads_raise_the_long_read_estimate(tmp_path):
    """#475: minimap2's per-thread buffers grow with read length."""
    ref = _hs38(tmp_path)

    def total(read_length: float | None) -> int:
        return alignment_memory.estimate_mapping_memory(
            ref, "minimap2", threads="4", memory="256M", samblaster=False,
            preset="map-ont", read_length=read_length, input_bytes=ONT_CRAM_BYTES,
        ).total  # fmt: skip

    assert total(10_000) == total(None) < total(60_000)


def test_minimap2_small_short_read_input_does_not_get_the_genome_fallback():
    """A few-MB FASTQ pair aligned with minimap2 sr and samblaster must not be
    budgeted (and warned about) as the 680-million-read genome fallback."""
    options = {"threads": "2", "memory": "256M", "samblaster": True, "preset": "sr"}
    small = alignment_memory.estimate_mapping_memory(
        None, "minimap2", input_bytes=5_000_000, **options
    )
    unknown = alignment_memory.estimate_mapping_memory(None, "minimap2", **options)
    assert small.samblaster < 10 * 1024**2 < GIB < unknown.samblaster


@pytest.mark.parametrize("name", ["ref.fa", "ref.fa.gz"])
def test_minimap2_tiny_reference_without_fai_is_not_budgeted_as_human(tmp_path, name):
    """minimap2 needs no .fai, so a small FASTA without one is bounded by its
    size rather than given the 3.2-gigabase human fallback."""
    ref = tmp_path / name
    ref.write_bytes(b">chr1\n" + b"ACGT" * 25_000 + b"\n")
    estimate = alignment_memory.estimate_mapping_memory(
        str(ref), "minimap2", threads="1", memory="256M", samblaster=False
    )
    assert estimate.index_resident < 10 * 1024**2


@needs_tools("minimap2", "samtools")
def test_tiny_minimap2_alignment_with_many_threads_does_not_warn(tmp_path, monkeypatch):
    """#450 review: aligning a few-KB FASTQ at many threads with the default
    --memory (1G+ per thread) on a small CI runner warned of ~6-15 GiB and
    suggested --threads 1 --memory 256M; samtools sort only buffers the reads it
    receives."""
    genome = "".join(random.Random(450).choice("ACGT") for _ in range(20_000))
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": genome})
    reads = tmp_path / "reads.fastq"
    reads.write_text(
        "".join(
            f"@r{i}\n{genome[i * 90 : i * 90 + 2000]}\n+\n{'I' * 2000}\n"
            for i in range(50)
        ),
        encoding="utf-8",
    )
    # 8 sort threads at 512M would need 7 GiB of full buffers, more than the
    # 2 GiB available. Real samtools sort reserves -@ x -m up front, so keep
    # that small enough for any CI runner to allocate (#774, flaky bam_mem
    # allocation failures). Upstream minimap2: a GPU backend's buffers would
    # not fit in 2 GiB.
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 2 * GIB)
    result = results.CommandResult("reads align")
    with results.collecting(result):
        run_wgsextract(
            "reads", "align", "--r1", str(reads), "--ref", str(ref), "--platform", "hifi",
            "--aligner", "minimap2", "--threads", "8", "--memory", "512M",
            "--native-aligners", "off", "--outdir", str(tmp_path / "out"),
        )  # fmt: skip
    assert Path(tmp_path, "out", "reads_aligned.bam").is_file()
    assert "alignment_memory" not in {warning.code for warning in result.warnings}

    # A whole genome's reads at the same settings still don't fit.
    result = results.CommandResult("align")
    with results.collecting(result):
        alignment_memory.check_mapping_memory(
            str(ref), "minimap2", threads="8", memory="512M", samblaster=False,
            preset="map-hifi", input_bytes=100 * 10**9,
        )  # fmt: skip
    assert [warning.code for warning in result.warnings] == ["alignment_memory"]


def _prepared_memory_reads(tmp_path: Path, pairs: int) -> tuple[Path, Path, Path]:
    """Reuse immutable deterministic FASTQs and copy a writable indexed ref."""
    samtools = shutil.which("samtools")
    bwa = shutil.which("bwa")
    if (
        samtools is None
        or bwa is None
        or not (cacheable_tool(samtools) and cacheable_tool(bwa))
    ):
        genome = "".join(random.Random(781).choices("ACGT", k=50_000))
        ref = write_fasta(tmp_path / "ref.fa", {"chr1": genome})
        r1, r2 = tmp_path / "reads_R1.fastq", tmp_path / "reads_R2.fastq"
        write_read_pairs(genome, r1, r2, [i * 7 % 49_000 for i in range(pairs)])
        return ref, r1, r2

    resolved_samtools = str(Path(samtools).resolve())
    resolved_bwa = str(Path(bwa).resolve())
    bwa_digest = hashlib.sha256(Path(resolved_bwa).read_bytes()).digest()

    def build_ref(root: Path) -> None:
        genome = "".join(random.Random(781).choices("ACGT", k=50_000))
        fasta = write_fasta(root / "ref.fa", {"chr1": genome})
        run_command([resolved_bwa, "index", str(fasta)], capture_output=True)

    ref_names = (
        "ref.fa",
        "ref.fa.fai",
        *(f"ref.fa{s}" for s in bwa_index.INDEX_SUFFIXES),
    )
    ref_key = b"alignment-memory-ref\0" + _SELF_SOURCE_DIGEST + bwa_digest
    prepared_ref = prepared_files(ref_key, resolved_samtools, ref_names, build_ref)
    ref = tmp_path / "ref.fa"
    for suffix in ("", ".fai", *bwa_index.INDEX_SUFFIXES):
        copy_prepared(prepared_ref / f"ref.fa{suffix}", Path(f"{ref}{suffix}"))

    def build_reads(root: Path) -> None:
        genome = "".join(random.Random(781).choices("ACGT", k=50_000))
        write_read_pairs(
            genome,
            root / "reads_R1.fastq",
            root / "reads_R2.fastq",
            [i * 7 % 49_000 for i in range(pairs)],
        )

    reads_key = f"alignment-memory-reads:{pairs}".encode() + b"\0" + _SELF_SOURCE_DIGEST
    prepared_reads = prepared_files(
        reads_key, resolved_samtools, ("reads_R1.fastq", "reads_R2.fastq"), build_reads
    )
    return ref, prepared_reads / "reads_R1.fastq", prepared_reads / "reads_R2.fastq"


def _align_logged(
    tmp_path: Path, pairs: int, *options: str
) -> tuple[list[str], int, str]:
    """Align ``pairs`` read pairs with bwa through the CLI with a run log: the
    samtools sort command it ran, the output's primary records and the log."""
    from wgsextract_cli.main import main

    ref, r1, r2 = _prepared_memory_reads(tmp_path, pairs)
    log = tmp_path / "run.log"
    try:
        main([
            "reads", "align", "--r1", str(r1), "--r2", str(r2), "--ref", str(ref),
            "--aligner", "bwa", "--native-aligners", "off",
            "--outdir", str(tmp_path / "out"), "--log-file", str(log), *options,
        ])  # fmt: skip
    except SystemExit as exit:
        assert not exit.code
    commands = json.loads(Path(f"{log}.provenance.json").read_text(encoding="utf-8"))[
        "commands"
    ]
    sort = next(c for c in commands if Path(c[0]).stem == "samtools" and c[1] == "sort")
    bam = tmp_path / "out" / "reads_aligned.bam"
    primary = run_command(
        [get_tool_path("samtools"), "view", "-c", "-F", "0x900", str(bam)],
        capture_output=True,
    ).stdout
    return sort, int(primary), log.read_text(encoding="utf-8")


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    ("pairs", "total", "reason"),
    [(300, 4 * GIB, "MB of reads fill"), (4000, GIB // 8, "half of the effective")],
)
def test_many_sort_threads_get_buffers_samtools_can_reserve(
    tmp_path, ram, pairs, total, reason
):
    """#781: samtools sort mallocs all of -@ × -m when it starts, so 8 threads
    at --memory 2G on a small machine failed with "couldn't allocate memory for
    bam_mem" (and the aligner died of a broken pipe), however few reads it had.
    The sort now gets no more than its reads can fill, nor half the RAM."""
    ram(total)
    sort, primary, log = _align_logged(
        tmp_path, pairs, "--threads", "8", "--memory", "2G"
    )
    assert primary == 2 * pairs
    threads, memory = int(sort[sort.index("-@") + 1]), sort[sort.index("-m") + 1]
    assert memory.endswith("M") and threads * int(memory[:-1]) * MIB <= total // 2
    assert "Lowering samtools sort memory from 2G" in log and reason in log


@needs_tools("bwa", "samtools")
@pytest.mark.parametrize(
    ("pairs", "memory", "max_mib", "reason"),
    [
        (30_000, "auto", 64, None),
        (30_000, "2G", 128, "half of the effective"),
        (300, "auto", 16, "MB of reads fill"),
    ],
    ids=["large-auto", "large-explicit", "small-auto"],
)
def test_1232_sort_fits_process_memory_limit(
    tmp_path, monkeypatch, pairs, memory, max_mib, reason
):
    """A 128 GiB host must not drive sort allocations in a 2 GiB cgroup."""
    fake_files = {
        Path("/proc/self/cgroup"): "0::/\n",
        Path("/proc/self/mountinfo"): "",
        Path("/sys/fs/cgroup/memory.max"): str(2 * GIB),
        Path("/sys/fs/cgroup/memory.current"): str(32 * MIB),
        Path("/sys/fs/cgroup/memory.stat"): "inactive_file 0\n",
    }
    read_text = Path.read_text

    def read_os_file(path, *args, **kwargs):
        if path in fake_files:
            return fake_files[path]
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_os_file)
    monkeypatch.setattr(
        alignment_memory.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=128 * GIB, available=120 * GIB),
    )
    sort, primary, log = _align_logged(
        tmp_path, pairs, "--threads", "8", "--memory", memory
    )
    assert primary == 2 * pairs
    # contract: explicit worker count is preserved; aggregate sort buffers leave
    # room for the rest of the pipeline inside the cgroup, even on a large host.
    assert sort[sort.index("-@") + 1] == "8"
    per_thread = sort[sort.index("-m") + 1]
    assert per_thread.endswith("M") and 0 < int(per_thread[:-1]) <= max_mib
    if reason:
        assert reason in log


@needs_tools("bwa", "samtools")
def test_sort_memory_within_the_machine_and_input_is_passed_unchanged(tmp_path, ram):
    """#781: only a sort budget samtools can't reserve, or its reads can't
    fill, is lowered."""
    ram(64 * GIB)
    sort, primary, log = _align_logged(
        tmp_path, 1000, "--threads", "1", "--memory", "32M"
    )
    assert primary == 2000
    # contract: the user's --memory is the sort's per-thread buffer.
    assert sort[sort.index("-m") + 1] == "32M"
    assert "Lowering samtools sort memory" not in log


@needs_tools("samtools")
def test_1232_sub_mib_per_thread_budget_allows_collation_but_not_sort(tmp_path, ram):
    """Collation sizes buckets from total memory, not samtools sort's floor."""
    from wgsextract_cli import api

    input_bam = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:1000",
            "pair\t99\tchr1\t10\t60\t1M\t=\t30\t21\tA\tI",
            "pair\t147\tchr1\t30\t60\t1M\t=\t10\t-21\tC\tI",
        ],
        tmp_path / "reads.bam",
    )
    ram(16 * MIB)
    options = {"input": input_bam, "outdir": tmp_path, "threads": 8, "memory": "auto"}
    api.reads.convert(
        api.ReadsConvertParams(to="fastq", **options, r1="r1.fq", r2="r2.fq")
    )
    assert (tmp_path / "r1.fq").read_text(encoding="utf-8").splitlines()[:2] == [
        "@pair",
        "A",
    ]
    assert (tmp_path / "r2.fq").read_text(encoding="utf-8").splitlines()[:2] == [
        "@pair",
        "G",
    ]
    with pytest.raises(api.CommandFailed, match=r"minimum.*1 MiB.*--threads"):
        api.reads.sort(api.ReadsSortParams(**options))
    assert not list(tmp_path.glob("*_sorted.bam"))


def test_guard_counts_the_sort_buffers_samtools_reserves(tmp_path, monkeypatch):
    """#781: the guard capped its sort estimate at what a tiny input fills, so
    it approved 8 × 2G of sort buffers that samtools reserves up front."""
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "ACGT" * 5_000})
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * GIB)
    result = results.CommandResult("align")
    with results.collecting(result):
        alignment_memory.check_mapping_memory(
            str(ref), "minimap2", threads="8", memory="2G", samblaster=False,
            preset="map-hifi", input_bytes=200_000,
        )  # fmt: skip
    assert [warning.code for warning in result.warnings] == ["alignment_memory"]


def test_total_memory_keeps_a_cgroup_limit_whose_usage_is_unreadable(
    tmp_path, monkeypatch
):
    """#690 review: with a readable memory.max but no memory.current, RAM
    capacity fell back to the host's free memory, above the cgroup's limit."""
    from functools import partial

    membership = tmp_path / "membership"
    membership.write_text("0::/\n", encoding="utf-8")
    (tmp_path / "memory.max").write_text(str(8 * GIB), encoding="utf-8")
    monkeypatch.setattr(
        alignment_memory,
        "_cgroup_limits",
        partial(alignment_memory._cgroup_limits, membership, tmp_path),
    )
    monkeypatch.setattr(
        alignment_memory.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=64 * GIB, available=60 * GIB),
    )
    assert alignment_memory.total_memory() == 8 * GIB


def test_minimap2_needs_at_least_its_measured_hs38_index_build():
    """#690 review: on a human reference minimap2 can't run in less RAM than
    its map-ont index build, measured at 11.17 GiB (docs/resource_estimates.md),
    whichever phase its total estimate picks for a large input."""
    least = alignment_memory.least_mapping_memory(
        None, "minimap2", preset="map-ont", input_bytes=100 * 10**9
    )
    assert least >= 11.17 * GIB


def test_2656_windows_memory_status_struct_layout_and_binding(monkeypatch):
    import ctypes
    import sys
    from ctypes import wintypes

    status_type = alignment_memory._WindowsMemoryStatus
    assert ctypes.sizeof(status_type) == 64
    assert status_type.total_physical.offset == 8
    assert status_type.available_commit.offset == 32

    def fake_global_memory_status_ex(status_ptr):
        assert status_ptr._obj.length == 64
        status_ptr._obj.available_commit = 12 * GIB
        return 1

    kernel32 = SimpleNamespace(GlobalMemoryStatusEx=fake_global_memory_status_ex)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda name, *, use_last_error=False: kernel32,
        raising=False,
    )
    assert alignment_memory.windows_available_commit() == 12 * GIB
    assert fake_global_memory_status_ex.argtypes == (ctypes.POINTER(status_type),)
    assert fake_global_memory_status_ex.restype is wintypes.BOOL


@pytest.mark.parametrize(
    ("preset", "load_bytes", "seconds"),
    [("map-ont", 9_299_767_623, 8), ("map-pb", 7_129_821_845, 6)],
)
def test_minimap2_saved_index_changes_only_build_peak(
    tmp_path, preset, load_bytes, seconds
):
    ref = _hs38(tmp_path)
    options = {"samblaster": False, "preset": preset, "memory": "64M"}
    fresh = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", input_bytes=100, **options
    )
    saved = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", input_bytes=100, saved_index=True, **options
    )
    assert saved.total == ({"map-ont": 9_836_638_535, "map-pb": 7_874_392_408}[preset])
    assert saved.total < fresh.total
    assert (
        alignment_memory.least_mapping_memory(
            ref, "minimap2", input_bytes=100, saved_index=True, **options
        )
        == load_bytes + GIB // 2
    )
    assert alignment_memory.minimap2_startup_seconds(ref, preset, True) == seconds
    large = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", threads="5", input_bytes=ONT_CRAM_BYTES, **options
    )
    assert (
        alignment_memory.estimate_mapping_memory(
            ref,
            "minimap2",
            threads="5",
            input_bytes=ONT_CRAM_BYTES,
            saved_index=True,
            **options,
        )
        == large
    )


@pytest.mark.parametrize(
    ("remaining", "bounded"), [(13 * GIB - 1, True), (13 * GIB, False)]
)
def test_saved_ont_batch_respects_windows_job_headroom(monkeypatch, remaining, bounded):
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 32 * GIB)
    _windows_commit(
        monkeypatch, 32 * GIB, _windows_job.JobMemory(remaining + 2 * GIB, 2 * GIB)
    )
    assert alignment_memory.needs_small_ont_batch() is bounded


def test_small_ont_batch_credits_only_measured_mapping_savings(tmp_path):
    ref = _hs38(tmp_path)

    def estimate(preset, bounded, size=ONT_CRAM_BYTES):
        return alignment_memory.estimate_mapping_memory(
            ref,
            "minimap2",
            threads="4",
            memory="64M",
            samblaster=False,
            preset=preset,
            saved_index=True,
            input_bytes=size,
            small_ont_batch=bounded,
        )

    default = estimate("map-ont", False)
    bounded = estimate("map-ont", True)
    assert default.working - bounded.working == GIB
    assert bounded.index_resident == default.index_resident
    assert bounded.total > 8.5 * GIB
    assert estimate("map-ont", True, 100) == estimate("map-ont", False, 100)
    for preset in ("sr", "map-hifi", "map-pb"):
        assert estimate(preset, True) == estimate(preset, False)


def test_minimap2_no_saved_hifi_discount_and_low_memory_advice(tmp_path, monkeypatch):
    ref = _hs38(tmp_path)
    options = {"samblaster": False, "threads": "2", "memory": "64M", "input_bytes": 100}
    fresh = alignment_memory.estimate_mapping_memory(
        ref, "minimap2", preset="map-hifi", **options
    )
    assert (
        alignment_memory.estimate_mapping_memory(
            ref, "minimap2", preset="map-hifi", saved_index=True, **options
        )
        == fresh
    )
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * GIB)
    result = results.CommandResult("align")
    with results.collecting(result):
        alignment_memory.check_mapping_memory(
            ref, "minimap2", preset="map-ont", **options
        )
    [warning] = result.warnings
    assert "13 GB of RAM once" in warning.message
    assert "copy or download" in warning.message


def test_preflight_minimap2_saved_index_uses_measured_load_only_when_selected(tmp_path):
    ref = _hs38(tmp_path)
    reads = tmp_path / "long.fq"
    reads.write_bytes(b"@one\nA\n+\nI\n")
    options = {
        "input_paths": [str(reads)],
        "reference": ref,
        "output_dir": str(tmp_path),
        "aligner": "minimap2",
        "preset": "map-ont",
        "samblaster": False,
        "memory": "64M",
    }
    fresh = resources.estimate_resources("align", **options)
    saved = resources.estimate_resources("align", saved_index=True, **options)
    assert "Estimated minimap2 index startup: 80.0 seconds." in fresh.notes
    assert "Estimated minimap2 index startup: 8.0 seconds." in saved.notes
    assert saved.resources[0].estimated_bytes == 9_836_638_535


def test_2977_tiny_reference_workflows_ignore_this_computers_memory(
    ram: Callable[..., None], request: pytest.FixtureRequest
) -> None:
    from wgsextract_cli.core.alignment import memory

    ram(2 * 1024**3, 1024**3)
    request.getfixturevalue("reference_memory_capacity")

    assert memory.total_memory() == memory.available_memory() == 16 * 1024**3


def test_commit_budget_keeps_known_job_when_system_unknown():
    limits = alignment_memory.WindowsCommitLimits(None, 3 * GIB)
    assert limits.system is None
    assert limits.budget(alignment_memory.BwaCommit(6 * GIB, 2 * GIB, 0)).short


def test_compressed_reference_bound_covers_repetitive_bases(tmp_path):
    import gzip

    path = tmp_path / "ref.fa.gz"
    path.write_bytes(gzip.compress(b">1\n" + b"A" * 1_000_000 + b"\n"))
    assert alignment_memory._fasta_bases_bound(str(path)) >= 1_000_000


@pytest.mark.parametrize("planning", [False, True])
def test_reference_memory_bound_does_not_recall_placeholder(
    tmp_path, monkeypatch, planning
):
    import builtins
    from contextlib import nullcontext

    from wgsextract_cli.core import online_only
    from wgsextract_cli.core.execution_context import bound

    ref = tmp_path / "ref.fa"
    ref.write_bytes(b">chr1\nAAAA\n")
    opened = []
    real_open = builtins.open

    def record_open(path, *args, **kwargs):
        opened.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", record_open)
    monkeypatch.setattr(
        online_only, "is_cloud_offline_path", lambda path: Path(path) == ref
    )
    with (
        bound(server_job=True),
        online_only.local_reads_only() if planning else nullcontext(),
    ):
        assert (
            alignment_memory._fasta_bases_bound(str(ref))
            == alignment_memory._HUMAN_REFERENCE_BASES
        )
    assert opened == []
