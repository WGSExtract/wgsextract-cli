"""Memory budgets for the concurrent native BWA/MEM2 and minimap2 alignment
pipelines.

Full 30x H2 measured a 17–17.5 GiB BWA working set including paged-out memory,
not just its capped resident peak. Budget index files, aligner working
memory, roughly 6 GiB samblaster signatures, sort plus 25%, and bookkeeping
with input-read-scaled transient headroom: about 18 GiB for BWA or 29 GiB
for MEM2 at six threads/256M and 680 million reads. Ultima BWA working memory
uses the HG008 300-bp, fixed-K100M thread-dependent envelope instead of the
ordinary short-read 2 GiB allowance. These are estimates, not an allocation
or a hard limit.
"""

__lazy_modules__ = ["psutil"]

import ctypes
import logging
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import psutil as psutil

from wgsextract_cli.core.alignment._host_memory import (
    DECODED_BYTES_PER_INPUT_BYTE as DECODED_BYTES_PER_INPUT_BYTE,
)
from wgsextract_cli.core.alignment._host_memory import (
    _cgroup_available_memory as _cgroup_available_memory,
)
from wgsextract_cli.core.alignment._host_memory import (
    _cgroup_limits as _cgroup_limits,
)
from wgsextract_cli.core.alignment._host_memory import (
    _cgroup_mount_root as _cgroup_mount_root,
)
from wgsextract_cli.core.alignment._host_memory import (
    available_memory as available_memory,
)
from wgsextract_cli.core.alignment._host_memory import (
    parse_memory as parse_memory,
)
from wgsextract_cli.core.alignment._host_memory import (
    total_memory as total_memory,
)
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.online_only import may_read, reference_read
from wgsextract_cli.core.paths import append_suffix
from wgsextract_cli.core.ref_library.metadata_io import read_fai_lengths
from wgsextract_cli.core.result_context import warn

_GIB = 1024**3
_HUMAN_REFERENCE_BASES = 3_217_346_917
_INDEX_PARTS = {
    "bwa": ((".bwt", ".sa", ".pac"), 1.75),
    "bwa-mem2": ((".0123", ".bwt.2bit.64", ".pac"), 5.5),
    # wgse-bwa-mem2 0.5.0 and later map without the .0123 file, as bwa-mem3 does.
    "wgse-bwa-mem2": ((".bwt.2bit.64", ".pac"), 3.5),
    # bwa-mem3 maps with bwa-mem2's index but without its .0123 file.
    "bwa-mem3": ((".bwt.2bit.64", ".pac"), 3.5),
    # Checkpoints halve, and stride-16 packed suffix samples take less
    # than half the space. Keep the full packed reference (0.25 bytes/base).
    "bwa-mem3-compact": ((".bwt.2bit.64", ".pac"), 1.875),
}
_ALIGNER_WORKING_BYTES = 2 * _GIB
_H2_INPUT_READS = 679_639_896
# H2 samblaster peaked at 17.7 bytes/pair; allow 19 (9.5/individual read).
_SAMBLASTER_BYTES_PER_PAIR = 19
_PIPELINE_OVERHEAD_BYTES = _GIB // 2
# Full H2 RSS/anonymous+swap observations require headroom beyond steady stages.
_H2_TRANSIENT_BYTES = 5 * _GIB // 2
_BWA_BATCH_BASES = 100_000_000
# wgse-bwa --metal 0.7.0 at -K 100M, 8 threads, 5M HG002 pairs on hs38 peaked
# at 8.76 GB RSS against Bioconda bwa's 7.96 GB: its GPU buffers and a second
# chunk of reads in flight. After 20M reads (on Macs with 16 GiB or more) it
# adds a denser suffix-array sample, one 33-bit entry per 32 of the 2n+1 rows
# (0.76 GiB for hs38; native/README.md, Memory). wgse-bwa --cuda 0.10.0 adds
# about as much host memory (pinned batch buffers and the same samples).
_BWA_GPU_BYTES = 3 * _GIB // 4
_BWA_GPU_DENSE_SA_AFTER_READS = 20_000_000
# bwa-mem3 estimates its own peak as its index plus 1 GiB plus 24 bytes per
# base of a batch (native/README.md, Memory); --metal adds about 0.2 GiB.
_BWA_MEM3_WORKING_BYTES = _GIB + 24 * _BWA_BATCH_BASES
BWA_MEM3_METAL_BYTES = _GIB // 4
# --cuda's pinned batch buffers: its peak was 0.5 GiB above the CPU backend's on
# full-5m at 8 threads (native/README.md).
BWA_MEM3_CUDA_BYTES = _GIB // 2
# wgse-minimap2 --cuda's pinned batch buffers and CUDA context: its peak RSS was
# 0.8 GiB above the CPU backend's for HiFi and ONT at 8 threads (native/README.md).
MINIMAP2_CUDA_BYTES = _GIB
# Without a saved index, minimap2 2.31 builds from FASTA. On hs38 (3.10
# Gbases) the build peaked at 11.1-11.3 GiB with every preset but map-pb's
# homopolymer-compressed 8.6 GiB. The built index (as a saved .mmi) is smaller:
# the build's scratch is freed before mapping starts.
MINIMAP2_BUILD_ADVICE = (
    "Building a saved human minimap2 index needs about 13 GB of RAM once. "
    "You can copy or download a matching .mmi and .mmi.json pair from a trusted source instead."
)


# Full hs38: saved ONT mapped at up to 8.924 GB private, CLR at 6.806 GB.
# Keep the higher build estimate for HiFi: loading exceeded a 9 GiB cap.
_MINIMAP2_LOAD_BYTES_PER_BASE = {"map-ont": 3.0, "map-pb": 2.3}
_MINIMAP2_BUILD_BYTES_PER_BASE = {"map-pb": 3.05}
_MINIMAP2_BUILD_DEFAULT = 3.95
_MINIMAP2_INDEX_BYTES_PER_BASE = {
    "map-ont": 2.35,
    "map-hifi": 1.86,
    "lr:hq": 1.86,
    "map-pb": 1.82,
    "sr": 2.80,
}
# Mapping holds batches of -K 500M bases (read, mapped, written) beside the
# index, plus each thread's alignment buffers, which grow with read length:
# 40k HG002 ONT reads (20 kb mean) at -t 4 peaked 4.2 GiB above the index.
_MINIMAP2_BATCH_BYTES = 5 * _GIB // 2
# That is about 5.4 bytes per batched base, so read files smaller than about
# 30 MB (DECODED_BYTES_PER_INPUT_BYTE) fill one smaller batch. The same bound
# caps the threads' work, which only grows as reads arrive.

# Saved hs38, upstream map-ont: two full 500M batches peaked at 10.91 GiB
# committed. Add 15% and round up, covering the earlier 12.6 GiB genome peak.
# Credit only the 1 GiB saving seen even on the smaller slice.
# minimap2 keeps up to 500 MB per thread after a long read; release it above
# 100 MB. Neither option changes the records (#3040).
ONT_BATCH_ARGS = ("-K", "10M", "--cap-kalloc", "100M")
_ONT_DEFAULT_BUDGET = 13 * _GIB
_MINIMAP2_THREAD_BYTES = _GIB // 2
# Whole-genome HG002 ONT (#475: PAO83395, 20 kb mean, 32 kb N50, hs38) peaked
# 5.8 GiB above the index at both -t 4 and -t 5 while its 15.5 GiB cgroup was
# full, so these are lower bounds; -t 5 -m 256M was OOM-killed after 5 hours
# against a 13.85 GiB estimate. Long reads' per-thread buffers grow with their
# length (a 40k-read slice of the same run stayed 1.6 GiB lower), so allow
# 0.85 GiB per thread at a 20 kb mean read length and scale it for longer reads.
_LONG_READ_THREAD_BYTES = 0.85 * _GIB
_LONG_READ_CALIBRATION_LENGTH = 20_000
# samtools sort held 1.65-1.70 times -m per thread of these records.
_LONG_READ_SORT_FACTOR = 1.75
# samtools fastq peaked at 1.0 GiB decoding the CRAM, beside the other stages.
_LONG_READ_DECODER_BYTES = _GIB
_LONG_READ_HEADROOM = 0.10


class MappingMemory(NamedTuple):
    index_resident: int
    working: int
    samblaster: int
    sort: int
    overhead: int
    headroom: int = 0

    @property
    def total(self) -> int:
        return sum(self)

    @property
    def essential(self) -> int:
        """What the aligner can't run without: its index and working memory,
        and the pipeline's base overhead. The sort's buffers, samblaster's
        table and read-scaled transients can swap, slowly (#690)."""
        return self.index_resident + self.working + _PIPELINE_OVERHEAD_BYTES

    def bwa_commit(self, gpu_bytes: int, collation: int = 0) -> "BwaCommit":
        """Windows charges the WDDM device index and scratch as well as the
        host buffers already in working memory (#1119, #2987). Include any
        implicit dense SA in the device copy, too."""
        device = self.index_resident + max(0, gpu_bytes - _GIB // 4) if gpu_bytes else 0
        largest = self.overhead + max(
            self.index_resident + self.working + device,
            self.samblaster,
            self.sort,
            collation,
        )
        return BwaCommit(self.total + collation + device, largest, device)


class BwaCommit(NamedTuple):
    total: int
    largest_process: int
    device: int


class CommitCheck(NamedTuple):
    needed: int
    available: int | None

    @property
    def short(self) -> bool:
        return self.available is not None and self.needed > self.available


class WindowsCommitLimits(NamedTuple):
    system: int | None
    job: int | None = None
    process: int | None = None
    job_unknown: bool = False

    @property
    def shared(self) -> int | None:
        limits = [limit for limit in (self.system, self.job) if limit is not None]
        return min(limits) if limits else None

    def budget(self, need: BwaCommit) -> CommitCheck:
        """The tightest check. Each child gets its own process allowance."""
        shared = self.shared
        if self.process is not None and (
            shared is None or self.process - need.largest_process < shared - need.total
        ):
            return CommitCheck(need.largest_process, self.process)
        return CommitCheck(need.total, shared)


class _PerformanceInformation(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", ctypes.c_uint32),
        ("ProcessCount", ctypes.c_uint32),
        ("ThreadCount", ctypes.c_uint32),
    ]


def windows_commit_limits() -> WindowsCommitLimits:
    """System and job headroom are shared; the process cap applies separately."""
    if sys.platform != "win32":
        return WindowsCommitLimits(None)
    from ctypes import wintypes

    from wgsextract_cli.core import _windows_job

    job = _windows_job.memory_limits()
    system = None
    try:
        info = _PerformanceInformation()
        query = ctypes.WinDLL("psapi", use_last_error=True).GetPerformanceInfo
        query.argtypes = (ctypes.POINTER(_PerformanceInformation), wintypes.DWORD)
        query.restype = wintypes.BOOL
        if (
            query(ctypes.byref(info), ctypes.sizeof(info))
            and info.PageSize
            and info.CommitLimit
        ):
            system = max(0, info.CommitLimit - info.CommitTotal) * info.PageSize
    except (AttributeError, OSError):
        pass
    try:
        process = windows_available_commit()
    except (AttributeError, OSError):
        process = None
    if job.process is not None:
        process = min(process, job.process) if process is not None else job.process
    return WindowsCommitLimits(system, job.remaining, process, job.unknown)


class _WindowsMemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("memory_load", ctypes.c_uint32),
        ("total_physical", ctypes.c_uint64),
        ("available_physical", ctypes.c_uint64),
        ("commit_limit", ctypes.c_uint64),
        ("available_commit", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64),
        ("available_virtual", ctypes.c_uint64),
        ("reserved", ctypes.c_uint64),
    ]


def windows_available_commit() -> int | None:
    """Bytes Windows can still commit (RAM + page file), not free page-file bytes."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    status = _WindowsMemoryStatus()
    status.length = ctypes.sizeof(status)
    query = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
    query.argtypes = (ctypes.POINTER(_WindowsMemoryStatus),)
    query.restype = wintypes.BOOL
    return int(status.available_commit) if query(ctypes.byref(status)) else None


def needs_small_ont_batch() -> bool:
    """Compare available RAM and Windows commit headroom with the mapper peak."""
    limits = windows_commit_limits()
    return any(
        budget is not None and budget < _ONT_DEFAULT_BUDGET
        for budget in (available_memory(), limits.system, limits.job, limits.process)
    )


def _working_memory(
    aligner: str,
    threads: int,
    reads: int | None,
    platform: str | None,
    read_length: float | None,
) -> int:
    if read_length is not None and (not math.isfinite(read_length) or read_length <= 0):
        raise ValueError("read_length must be finite and positive")
    if threads < 1:
        raise ValueError("threads must be positive")
    if aligner in {"bwa-mem3", "bwa-mem3-compact"}:
        return _BWA_MEM3_WORKING_BYTES
    if aligner != "bwa":
        return _ALIGNER_WORKING_BYTES
    if platform == "ultima":
        length = read_length if read_length is not None else 300
        batch_fraction = (
            min(1, reads * length / _BWA_BATCH_BASES) if reads is not None else 1
        )
        # HG008, hs38DH, -K 100M: BWA alone reached 9.18 GiB at t2 and
        # 14.70 GiB anonymous memory at t4, including its ~5.2 GiB index.
        # Allow 4.5/10 GiB working memory at 300 bp; longer reads cost more.
        working = (
            (threads * 11 * _GIB / 4 - _GIB) * max(0.5, length / 300) * batch_fraction
        )
    else:
        length = read_length if read_length is not None else 150
        working = _ALIGNER_WORKING_BYTES * max(1, length / 150) * max(1, threads / 6)
    return math.ceil(max(_ALIGNER_WORKING_BYTES, working))


def _long_read_preset(preset: str | None) -> bool:
    return preset is not None and preset != "sr"


def minimap2_startup_seconds(
    ref: str | None, preset: str | None, saved_index: bool
) -> float:
    """hs38 mapping startup (2 threads), rounded up; not a disk speed guarantee."""
    fresh, saved = {"map-ont": (80, 8), "map-pb": (60, 6), "map-hifi": (55, 55)}.get(
        preset or "", (0, 0)
    )
    return (
        (saved if saved_index else fresh)
        * _model_bases(ref, "minimap2")
        / 3_099_922_541
    )


def _minimap2_memory(
    bases: int,
    preset: str | None,
    threads: int,
    input_bytes: int | None,
    read_length: float | None = None,
    saved_index: bool = False,
    small_ont_batch: bool = False,
) -> tuple[int, int, int]:
    """(resident index, the build's scratch beyond it, mapping's working
    memory beyond it) for minimap2. An unknown preset gets the largest index.
    Long reads' thread buffers scale with their mean ``read_length`` above the
    calibration's."""
    if threads < 1:
        raise ValueError("threads must be positive")
    if read_length is not None and (not math.isfinite(read_length) or read_length <= 0):
        raise ValueError("read_length must be finite and positive")
    index = math.ceil(
        bases
        * _MINIMAP2_INDEX_BYTES_PER_BASE.get(
            preset or "", max(_MINIMAP2_INDEX_BYTES_PER_BASE.values())
        )
    )
    build = math.ceil(
        bases
        * _MINIMAP2_BUILD_BYTES_PER_BASE.get(preset or "", _MINIMAP2_BUILD_DEFAULT)
    )
    if saved_index and preset in _MINIMAP2_LOAD_BYTES_PER_BASE:
        build = math.ceil(bases * _MINIMAP2_LOAD_BYTES_PER_BASE[preset])
    batch = _MINIMAP2_BATCH_BYTES
    if small_ont_batch and saved_index and preset == "map-ont":
        batch -= _GIB
    per_thread: float = _MINIMAP2_THREAD_BYTES
    if _long_read_preset(preset):
        length = read_length or _LONG_READ_CALIBRATION_LENGTH
        per_thread = _LONG_READ_THREAD_BYTES * max(
            1, length / _LONG_READ_CALIBRATION_LENGTH
        )
    thread_work = math.ceil(threads * per_thread)
    if input_bytes is not None:
        decoded = max(0, input_bytes) * DECODED_BYTES_PER_INPUT_BYTE
        batch = min(batch, decoded)
        # One long read can still need a whole thread's alignment buffers.
        thread_work = min(thread_work, max(math.ceil(per_thread), decoded))
    return index, max(0, build - index), batch + thread_work


def _fasta_bases_bound(ref: str | None) -> int:
    """Bound plain FASTA by size; use the unknown-reference estimate for gzip."""
    try:
        size = Path(ref).stat().st_size if ref else 0
    except OSError:
        return 0
    if ref:
        if not may_read(ref):
            return _HUMAN_REFERENCE_BASES
        try:
            with reference_read(ref), open(ref, "rb") as stream:
                if stream.read(2) == b"\x1f\x8b":
                    # Compression ratio cannot bound sequence length. Use the
                    # same conservative estimate as other unknown references.
                    return _HUMAN_REFERENCE_BASES
        except OnlineOnlyError:
            return _HUMAN_REFERENCE_BASES
        except OSError:
            return 0
    return size


def reference_bases(ref: str | None) -> int:
    if not ref:
        return 0
    lengths = read_fai_lengths(ref)
    if lengths:
        return sum(lengths.values())
    # BWA indexes already carry the length, even before a FASTA .fai exists.
    try:
        with append_suffix(ref, ".ann").open(encoding="utf-8") as ann:
            return max(0, int(ann.readline().split()[0]))
    except (OSError, ValueError, IndexError):
        return 0


def bwa_gpu_memory(
    ref: str | None, reads: int | None, *, dense_sa_file: bool = False
) -> int:
    """What wgse-bwa's GPU backend (Metal or CUDA) needs beyond bwa's estimate.
    With a dense suffix-array file (``dense_sa_file``, counted as index memory) the GPU
    uses it rather than building its own denser sample."""
    if dense_sa_file or (reads is not None and reads <= _BWA_GPU_DENSE_SA_AFTER_READS):
        return _BWA_GPU_BYTES
    bases = reference_bases(ref) or _HUMAN_REFERENCE_BASES
    return _BWA_GPU_BYTES + math.ceil((2 * bases + 1) * 33 / (32 * 8))


def _model_bases(ref: str | None, aligner: str) -> int:
    """The reference bases the memory model sizes indexes by."""
    return (
        reference_bases(ref)
        or (_fasta_bases_bound(ref) if aligner == "minimap2" else 0)
        or _HUMAN_REFERENCE_BASES
    )


def least_mapping_memory(
    ref: str | None,
    aligner: str,
    *,
    memory: str = "256M",
    preset: str | None = None,
    saved_index: bool = False,
    input_bytes: int | None = None,
    read_length: float | None = None,
    gpu_bytes: int = 0,
    **options: Any,
) -> int:
    """What the aligner can't run without on one thread (#690): its index,
    its working memory and the pipeline's base overhead. For minimap2's long
    reads, the larger of its index build and its mapping, whichever phase
    the estimate's total picks."""
    one = estimate_mapping_memory(
        ref, aligner, threads="1", memory=memory, preset=preset, saved_index=saved_index,
        input_bytes=input_bytes, read_length=read_length, gpu_bytes=gpu_bytes,
        **options,
    )  # fmt: skip
    if aligner != "minimap2" or not _long_read_preset(preset):
        return one.essential
    index, build, mapping = _minimap2_memory(
        _model_bases(ref, aligner), preset, 1, input_bytes, read_length, saved_index
    )
    return index + max(build, mapping) + gpu_bytes + _PIPELINE_OVERHEAD_BYTES


def estimate_mapping_memory(
    ref: str | None,
    aligner: str,
    *,
    threads: str = "1",
    alignment_threads: str | None = None,
    memory: str = "512M",
    samblaster: bool = True,
    reads: int | None = None,
    platform: str | None = None,
    read_length: float | None = None,
    preset: str | None = None,
    saved_index: bool = False,
    small_ont_batch: bool = False,
    input_bytes: int | None = None,
    gpu_bytes: int = 0,
    dense_sa_bytes: int = 0,
    staged: bool = False,
) -> MappingMemory:
    """Peak memory of the alignment pipeline. ``preset`` is minimap2's, and
    ``input_bytes`` (the read files' size) bounds its batches. ``gpu_bytes``
    (an aligner's GPU backend: bwa_gpu_memory) counts as working memory,
    and ``dense_sa_bytes`` (wgse-bwa's dense suffix-array file) as index."""
    bases = _model_bases(ref, aligner)
    mapper_threads = int(alignment_threads or threads)
    amount, unit = parse_memory(memory)
    per_thread = amount * (1024**3 if unit == "G" else 1024**2)
    # samtools sort reserves -@ × -m when it starts (#781).
    reserved = int(int(threads) * per_thread)
    sort = int(reserved * 1.25)
    input_reads = max(0, reads) if reads is not None else _H2_INPUT_READS
    if aligner == "minimap2":
        long_read = _long_read_preset(preset)
        index, build, mapping = _minimap2_memory(
            bases,
            preset,
            mapper_threads,
            input_bytes,
            read_length,
            saved_index,
            small_ont_batch,
        )
        # A GPU backend's buffers are set up before the index builds or loads.
        build += gpu_bytes
        mapping += gpu_bytes
        # The build's scratch counts as working memory while it exceeds mapping's.
        working = max(build, mapping)
        overhead = _PIPELINE_OVERHEAD_BYTES
        if long_read:
            sort = int(int(threads) * per_thread * _LONG_READ_SORT_FACTOR)
            overhead += _LONG_READ_DECODER_BYTES
        if input_bytes is not None:
            decoded = max(0, input_bytes) * DECODED_BYTES_PER_INPUT_BYTE
            # samtools sort fills its buffers only with the reads it receives,
            # beyond the buffer it reserves.
            sort = max(reserved, min(sort, decoded))
            overhead = min(overhead, _PIPELINE_OVERHEAD_BYTES + decoded)
        if reads is None and input_bytes is not None:
            # A compressed short read takes at least 8 bytes.
            input_reads = min(input_reads, max(0, input_bytes) // 8)
        samblaster_bytes = (
            # Only short reads (preset sr) have their duplicates marked.
            (input_reads * _SAMBLASTER_BYTES_PER_PAIR + 1) // 2 if samblaster else 0
        )
        if not long_read:
            return MappingMemory(index, working, samblaster_bytes, sort, overhead)
        # Long reads' measured mapping peaks are lower bounds (see above). While
        # the index builds, no reads reach the sort and the decoder is blocked
        # on its pipe, so the measured build peak stands on its own.
        mapping_parts = (index, mapping, samblaster_bytes, sort, overhead)
        headroom = math.ceil(sum(mapping_parts) * _LONG_READ_HEADROOM)
        building = MappingMemory(
            index, build, samblaster_bytes, 0, _PIPELINE_OVERHEAD_BYTES
        )
        mapping_phase = MappingMemory(*mapping_parts, headroom)
        return max(building, mapping_phase, key=lambda phase: phase.total)
    suffixes, bytes_per_base = _INDEX_PARTS[aligner]
    # A missing/unknown index may be built later; don't omit it from the preflight.
    index = int(bases * bytes_per_base)
    if ref:
        try:
            parts = [append_suffix(ref, suffix).stat().st_size for suffix in suffixes]
            if aligner == "bwa-mem3-compact":
                parts[0] = (parts[0] + 1) // 2
            index = sum(parts)
        except OSError:
            pass
    result = MappingMemory(
        index + dense_sa_bytes,
        _working_memory(aligner, mapper_threads, reads, platform, read_length)
        + gpu_bytes,
        (input_reads * _SAMBLASTER_BYTES_PER_PAIR + 1) // 2 if samblaster else 0,
        sort,
        _PIPELINE_OVERHEAD_BYTES + input_reads * _H2_TRANSIENT_BYTES // _H2_INPUT_READS,
    )
    if staged:
        if aligner not in {"bwa", "bwa-mem3-compact"} or not samblaster:
            raise ValueError(
                "Staged mapping requires paired BWA or compact bwa-mem3, and samblaster"
            )
        staged_mapping = result._replace(
            samblaster=0, sort=0, overhead=result.overhead + 5 * _GIB // 16
        )
        postprocess = MappingMemory(0, 0, result.samblaster, sort, 3 * _GIB // 4)
        return max(staged_mapping, postprocess, key=lambda phase: phase.total)
    return result


def check_mapping_memory(
    ref: str,
    aligner: str,
    *,
    threads: str,
    alignment_threads: str | None = None,
    memory: str,
    samblaster: bool,
    reads: int | None = None,
    platform: str | None = None,
    read_length: float | None = None,
    additional_ram_bytes: int = 0,
    preset: str | None = None,
    saved_index: bool = False,
    small_ont_batch: bool = False,
    input_bytes: int | None = None,
    gpu_bytes: int = 0,
    dense_sa_bytes: int = 0,
    staged: bool = False,
    required: bool = False,
    label: str | None = None,
) -> None:
    """Log the alignment's memory estimate, and warn (or for bwa-mem2, or when
    ``required``, raise) with settings that fit when it exceeds the available
    memory. ``label`` names the aligner in messages (default ``aligner``)."""

    def estimate(threads: str, memory: str) -> MappingMemory:
        return estimate_mapping_memory(
            ref,
            aligner,
            threads=threads,
            alignment_threads=alignment_threads,
            saved_index=saved_index,
            small_ont_batch=small_ont_batch,
            memory=memory,
            samblaster=samblaster,
            reads=reads,
            platform=platform,
            read_length=read_length,
            preset=preset,
            input_bytes=input_bytes,
            gpu_bytes=gpu_bytes,
            dense_sa_bytes=dense_sa_bytes,
            staged=staged,
        )

    requested = estimate(threads, memory)
    available = available_memory()
    components = ", ".join(
        f"{name.replace('_', ' ')} {value / _GIB:.1f}"
        for name, value in zip(requested._fields, requested, strict=True)
    )
    if additional_ram_bytes:
        components += f", collation {additional_ram_bytes / _GIB:.1f}"
    total = requested.total + additional_ram_bytes
    # minimap2's estimate depends on the input's size only for samblaster.
    counted = aligner != "minimap2" or samblaster
    shown = label or aligner
    logging.info(
        "%s alignment memory estimate: %.2f GiB%s (%s GiB).",
        shown,
        total / _GIB,
        (
            " for "
            + (
                f"{reads:,}"
                if reads is not None
                else "unknown; 680-million-read fallback"
            )
            + " input reads"
        )
        if counted
        else "",
        components,
    )
    if total <= available:
        return
    message = (
        f"{shown} alignment is estimated to need {total / _GIB:.2f} GiB "
        f"but only {available / _GIB:.2f} GiB RAM is available "
        f"({components} GiB). Lower --memory (per sort thread) or --threads, "
        "or free memory."
    )
    if reads is None and counted:
        message += (
            " No reliable input read count was available; using a 680-million-read "
            "fallback. Larger inputs may need more."
        )
    if aligner in {"bwa-mem2", "wgse-bwa-mem2", "bwa-mem3-compact"} or required:
        raise WGSExtractError(message + " Use --aligner bwa for its smaller index.")
    if aligner == "minimap2" and not saved_index:
        message += (
            f" minimap2 builds a {requested.index_resident / _GIB:.1f} GiB index of "
            "the reference however few threads it has."
        )
        if preset in _MINIMAP2_LOAD_BYTES_PER_BASE:
            message += f" {MINIMAP2_BUILD_ADVICE}"
    fit = _fitting_settings(
        lambda t, m: estimate(t, m).total + additional_ram_bytes <= available,
        int(threads),
        memory,
        # BWA's advice keeps the per-sort-thread memory.
        lower_memory=aligner == "minimap2",
    )
    if fit:
        message += (
            f" This estimate fits with --threads {fit[0]} --memory {fit[1]}; "
            "requested settings are unchanged."
        )
    else:
        least = estimate(
            "1", _SMALLEST_SORT_MEMORY if aligner == "minimap2" else memory
        )
        message += (
            " Even one thread exceeds the available-memory estimate: it needs "
            f"{(least.total + additional_ram_bytes) / _GIB:.1f} GiB."
        )
    if aligner == "bwa" and not gpu_bytes:
        message += " The CPU alignment may run slowly and use swap space."
    message += f" Continuing with {aligner}."
    if aligner != "minimap2":
        # Without a read count BWA's estimate assumes a 680-million-read
        # genome, even for tiny inputs, so it stays a log line.
        logging.warning(message)
        return
    warn(
        "alignment_memory",
        message,
        aligner=aligner,
        estimated_gib=round(total / _GIB, 2),
        available_gib=round(available / _GIB, 2),
        suggested_threads=fit[0] if fit else None,
        suggested_memory=fit[1] if fit else None,
    )


_SMALLEST_SORT_MEMORY = "256M"


def _fitting_settings(
    fits: Callable[[str, str], bool], threads: int, memory: str, *, lower_memory: bool
) -> tuple[int, str] | None:
    """The most threads, then the most per-thread sort memory (no more than
    requested, down to 256M when ``lower_memory``), that ``fits``."""
    amount, unit = parse_memory(memory)
    requested = amount * (1024 if unit == "G" else 1)
    memories = [memory]
    if lower_memory:
        memories += [
            f"{mib // 1024}G" if mib >= 1024 else f"{mib}M"
            for mib in (4096, 2048, 1024, 768, 512, 256)
            if mib < requested
        ]
    for candidate in range(threads, 0, -1):
        for option in memories:
            if fits(str(candidate), option):
                return candidate, option
    return None
