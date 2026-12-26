import gzip
import logging
import math
import platform
import re
import zlib
from collections.abc import Iterable
from os import fspath
from pathlib import Path

from wgsextract_cli.core.alignment._host_memory import (
    DECODED_BYTES_PER_INPUT_BYTE as DECODED_BYTES_PER_INPUT_BYTE,
)
from wgsextract_cli.core.alignment._host_memory import (
    current_total_memory,
)
from wgsextract_cli.core.alignment._host_memory import (
    parse_memory as parse_memory,
)
from wgsextract_cli.core.alignment._index_sidecars import (
    written_index as written_index,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.file_limits import open_file_limit_hint, raise_nofile_limit
from wgsextract_cli.core.paths import PathInput, append_suffix
from wgsextract_cli.core.resource_policy import samtools_thread_args


def alignment_index_candidates(path: PathInput) -> list[Path]:
    """Local sidecar names for a BAM/CRAM index."""
    file = Path(path)
    suffixes = (".bai", ".csi", ".crai")
    return [append_suffix(file, ext) for ext in suffixes] + [
        file.with_suffix(ext) for ext in suffixes
    ]


def alignment_index(path: PathInput) -> str | None:
    """The index of a BAM/CRAM (x.bam.bai, x.bai, x.cram.crai, ...), if any."""
    return next(
        (str(index) for index in alignment_index_candidates(path) if index.exists()),
        None,
    )


def indexed_output(path: PathInput) -> str:
    """The output name that makes samtools ``--write-index`` write
    written_index(path) as it writes path, without a separate index pass."""
    return f"{fspath(path)}##idx##{written_index(path)}"


def validate_crai_order(crai_path: Path) -> None:
    """Reject an inline ``--write-index`` CRAI whose same-reference containers
    have descending start coordinates (matching HTSlib ``cram_index.c``)."""
    prev_ref_id = -2
    prev_start = 0
    cur_offset: int | None = None
    cur_ref_id: int | None = None
    cur_min_start = 0

    def _flush_container() -> None:
        nonlocal prev_ref_id, prev_start
        if cur_offset is None:
            return
        if cur_ref_id is not None and cur_ref_id >= 0:
            if prev_ref_id == cur_ref_id and cur_min_start < prev_start:
                raise WGSExtractError(
                    "CRAM file is not sorted by chromosome / position; "
                    "cannot publish CRAM index."
                )
            prev_ref_id = cur_ref_id
            prev_start = cur_min_start
        else:
            prev_ref_id = -2
            prev_start = 0

    try:
        with gzip.open(crai_path, "rt", encoding="ascii") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) < 6:
                    raise ValueError("Malformed CRAI entry.")
                ref_id = int(parts[0])
                start = int(parts[1])
                offset = int(parts[3])
                if cur_offset != offset:
                    _flush_container()
                    cur_offset = offset
                    cur_ref_id = ref_id
                    cur_min_start = start
                elif cur_ref_id != ref_id:
                    cur_ref_id = -2
                elif start < cur_min_start:
                    cur_min_start = start
            _flush_container()
    except WGSExtractError:
        raise
    except (OSError, EOFError, zlib.error, ValueError) as exc:
        raise WGSExtractError(f"Invalid CRAM index {crai_path}: {exc}") from exc


_MIB = 1024**2
# samtools sort mallocs all of -@ × -m when it starts, and the kernel refuses
# an allocation beyond RAM plus swap, however few reads arrive (#781).
SORT_RAM_FRACTION = 0.5
SORT_OVERHEAD_BYTES = 256 * _MIB
# The least an input-filled buffer is lowered to: buffers this small only hold
# inputs smaller than they are.
_MIN_SORT_MIB = 16
_FD_HEADROOM = 16  # stdio, output/index, reference and library/runtime descriptors
_SORT_MAX_SPILLS = 64  # samtools >= 1.17 consolidates as it writes
SAMTOOLS_SORT_DEFAULT_MEMORY = "768M"


class SamtoolsSortLimitError(WGSExtractError):
    """The input cannot be safely sorted under the active descriptor limit."""


def estimated_sort_spills(
    decoded_bytes: int, threads: int, per_thread_bytes: int, *, consolidates: bool
) -> int:
    """Estimate peak on-disk runs, excluding the final in-memory batch.

    Since 1.17 samtools writes one file per full buffer and consolidates at
    64 files. Earlier versions write one file per worker per full buffer.
    Round the buffer count up because decoded input size is itself an estimate.
    """
    workers = max(1, threads)
    capacity = workers * per_thread_bytes
    batches = (decoded_bytes + capacity - 1) // capacity
    return min(batches, _SORT_MAX_SPILLS) if consolidates else batches * workers


def samtools_sort_consolidates() -> bool:
    from wgsextract_cli.core.dependency_checks import get_tool_version

    match = re.match(r"samtools\s+(\d+)\.(\d+)", get_tool_version("samtools") or "")
    return match is not None and tuple(map(int, match.groups())) >= (1, 17)


def samtools_sort_resources(
    threads: str,
    memory: str,
    *,
    input_bytes: int | None,
    decoded_bytes: int | None = None,
) -> tuple[str, str]:
    """Keep estimated sort spills within the child's open-file budget."""
    limit = raise_nofile_limit()
    if limit is None:
        return threads, memory
    budget = limit - _FD_HEADROOM
    if decoded_bytes is None:
        if budget >= _SORT_MAX_SPILLS and samtools_sort_consolidates():
            return threads, memory
        if budget < _SORT_MAX_SPILLS:
            raise SamtoolsSortLimitError(
                f"Cannot bound samtools sort spill files with an open-file "
                f"limit of {limit} and no decoded-size bound. "
                f"{open_file_limit_hint(_SORT_MAX_SPILLS + _FD_HEADROOM)}"
            )
        if input_bytes is None:
            logging.warning(
                "Cannot estimate spill files for an unsized stream. If samtools sort "
                "hits the open-file limit of %d, raise it or upgrade to samtools 1.17 or newer.",
                limit,
            )
            return threads, memory
        # Legacy samtools has no fixed cap. Use an estimate when only encoded
        # input size is available, not as proof when the limit is very low.
        decoded_bytes = input_bytes * DECODED_BYTES_PER_INPUT_BYTE

    count = max(1, int(threads))
    amount, unit = parse_memory(memory)
    per_thread = int(amount * (1024**3 if unit == "G" else _MIB))
    if per_thread < _MIB:
        raise WGSExtractError("samtools sort needs at least 1 MiB per thread.")
    total = count * per_thread
    spills = estimated_sort_spills(decoded_bytes, count, per_thread, consolidates=False)
    if budget >= 0 and spills <= budget:
        return threads, memory
    consolidates = samtools_sort_consolidates()
    spills = estimated_sort_spills(
        decoded_bytes, count, per_thread, consolidates=consolidates
    )
    if budget >= 0 and spills <= budget:
        return threads, memory

    # Older samtools spills more files with more workers. Concentrate the same
    # RAM in one worker rather than exceeding the caller's memory budget.
    serial_mib = total // _MIB
    if (
        not consolidates
        and serial_mib >= 1
        and estimated_sort_spills(
            decoded_bytes, 1, serial_mib * _MIB, consolidates=False
        )
        <= budget
    ):
        logging.info(
            "Using one samtools sort thread with %dM to stay within the open-file limit of %d.",
            serial_mib,
            limit,
        )
        return "1", f"{serial_mib}M"

    upgrade = (
        ""
        if consolidates
        else " Upgrade to samtools 1.17 or newer to consolidate spills."
    )
    memory_hint = (
        " Increasing --memory within available RAM can also reduce spills."
        if budget > 0
        else ""
    )
    raise SamtoolsSortLimitError(
        f"samtools sort may need {spills} spill files with {threads} threads and {memory} "
        f"per thread, but the open-file limit of {limit} leaves room for "
        f"{max(0, budget)} after reserving {_FD_HEADROOM} descriptors. "
        f"{open_file_limit_hint(spills + _FD_HEADROOM)}{upgrade}{memory_hint}"
    )


def samtools_merge_budget() -> int | None:
    limit = raise_nofile_limit()
    return None if limit is None else limit - _FD_HEADROOM


def check_samtools_merge_fds(inputs: int) -> None:
    budget = samtools_merge_budget()
    if budget is not None and inputs > budget:
        raise WGSExtractError(
            f"samtools merge needs to open {inputs} input files together, but the "
            f"open-file limit of {budget + _FD_HEADROOM} leaves room for {max(0, budget)}. "
            f"{open_file_limit_hint(inputs + _FD_HEADROOM)} Alternatively, merge fewer inputs at a time."
        )


def samtools_sort_options(
    threads: str,
    memory: str,
    *,
    input_bytes: int | None,
    decoded_bytes: int | None = None,
    total_threads: bool = False,
) -> list[str]:
    threads, memory = samtools_sort_resources(
        threads, memory, input_bytes=input_bytes, decoded_bytes=decoded_bytes
    )
    thread_args = samtools_thread_args(threads) if total_threads else ["-@", threads]
    return [*thread_args, "-m", memory]


def regular_files_bytes(paths: Iterable[PathInput]) -> int | None:
    """The total size of ``paths``, or None if one is not a regular file
    (a URL, pipe or device reports no size)."""
    files = [Path(path) for path in paths]
    if not all(file.is_file() for file in files):
        return None
    try:
        return sum(file.stat().st_size for file in files)
    except OSError:
        return None


def sort_memory(
    threads: str,
    memory: str,
    *,
    input_bytes: int | None = None,
    available_bytes: int | None = None,
    log: bool = True,
) -> str:
    """The per-thread memory (-m) to give samtools sort for a
    ``memory`` budget: no more than ``input_bytes`` of read files can fill
    (but at least 16M), and with -@ × -m at most SORT_RAM_FRACTION of
    effective RAM. When ``available_bytes`` is supplied, also leave room
    in available RAM for other pipeline allocations. ``log`` says when
    ``memory`` is lowered."""
    count = max(1, int(threads))
    amount, unit = parse_memory(memory)
    requested = amount * (1024 if unit == "G" else 1)
    total = current_total_memory()
    chosen = int(total * SORT_RAM_FRACTION) // count // _MIB
    reason = f"-@ × -m stays within half of the effective {total / 1024**3:.1f} GiB RAM"
    if chosen < 1 or requested < 1:
        raise WGSExtractError(
            "The sort memory budget cannot provide samtools sort's minimum "
            "of 1 MiB per thread; lower --threads or adjust --memory."
        )
    if input_bytes is not None:
        fill = max(0, input_bytes) * DECODED_BYTES_PER_INPUT_BYTE
        filled = max(math.ceil(fill / count / _MIB), _MIN_SORT_MIB)
        if filled < chosen:
            chosen = filled
            reason = f"{input_bytes / 1e6:.1f} MB of reads fill at most {fill / _MIB:.0f} MiB"
    if available_bytes is not None:
        # Buffers are not the whole working set; leave room for the decoder,
        # writer and allocations that grow with the buffers.
        buffers = max(0, available_bytes - SORT_OVERHEAD_BYTES)
        fitting = max(1, int(buffers * SORT_RAM_FRACTION) // count // _MIB)
        if fitting < chosen:
            chosen = fitting
            reason = f"{available_bytes / 1024**3:.2f} GiB of RAM available"
    if chosen >= requested:
        return memory
    if log:
        logging.info(
            "Lowering samtools sort memory from %s to %dM per thread (%d threads): "
            "%s, and the sort reserves all of -@ × -m when it starts.",
            memory,
            chosen,
            count,
            reason,
        )
    return f"{chosen}M"


def coordinate_sort_memory(
    threads: str,
    memory: str,
    *,
    memory_arg: str | None,
    input_bytes: int | None,
    log: bool = True,
) -> str:
    """Fit the standalone coordinate sort to RAM available now only in auto mode."""
    available = None
    if memory_arg is None or memory_arg.strip().lower() == "auto":
        from wgsextract_cli.core.alignment.memory import available_memory

        try:
            available = available_memory()
        except (OSError, ValueError):
            pass
    return sort_memory(
        threads, memory, input_bytes=input_bytes, available_bytes=available, log=log
    )


def _use_sambamba() -> bool:
    """sambamba is preferred where installed, except on macOS."""
    return platform.system() != "Darwin" and get_tool_path("sambamba") is not None


def get_sam_sort_cmd(
    out_file: PathInput,
    threads: str,
    memory: str,
    fmt: str = "BAM",
    reference: PathInput | None = None,
    name_sort: bool = False,
    temp_dir: PathInput | None = None,
    *,
    write_index: bool = False,
    input_bytes: int | None = None,
    decoded_bytes: int | None = None,
    total_threads: bool = False,
) -> list[str]:
    """
    Return a samtools command list for sorting SAM, BAM or CRAM from stdin.
    write_index has samtools index the BAM/CRAM as it writes it (written_index).
    """
    from wgsextract_cli.core.temp_directory import configured_temp_directory

    if temp_dir is None:
        temp_dir = configured_temp_directory()

    if write_index and (name_sort or fmt not in ("BAM", "CRAM")):
        raise ValueError("Only a coordinate-sorted BAM or CRAM can be indexed")
    out = indexed_output(out_file) if write_index else fspath(out_file)
    sort_options = samtools_sort_options(
        threads,
        memory,
        input_bytes=input_bytes,
        decoded_bytes=decoded_bytes,
        total_threads=total_threads,
    )
    cmd = ["samtools", "sort", *sort_options, "-o", out]
    if write_index:
        cmd.append("--write-index")
    if name_sort:
        cmd.append("-n")
    if temp_dir:
        cmd += ["-T", fspath(temp_dir)]
    elif write_index:
        # samtools before 1.14 derives the spill names from -o, ##idx## and
        # all, and htslib cuts each at ##idx##: every spill opens as out_file.
        cmd += ["-T", f"{fspath(out_file)}.tmp"]
    if fmt == "CRAM":
        cmd += ["-O", "CRAM"]
        if reference:
            cmd += ["--reference", fspath(reference)]
    elif fmt == "SAM":
        cmd += ["-O", "SAM"]
    else:
        cmd += ["-O", "BAM"]
    return cmd


def get_sam_index_cmd(
    file_path: PathInput,
    threads: str = "1",
    *,
    index: PathInput | None = None,
    prefer_sambamba: bool = True,
) -> list[str]:
    """Build an index command, preferring sambamba for BAM when allowed."""
    file = fspath(file_path)
    output = [] if index is None else [fspath(index)]
    if prefer_sambamba and file.lower().endswith(".bam") and _use_sambamba():
        return ["sambamba", "index", "-t", threads, file, *output]
    # samtools 1.10 accepts a positional output but not index -o.
    return ["samtools", "index", "-@", threads, file, *output]


def get_sam_view_cmd(
    threads: str = "1",
    fmt: str = "BAM",
    reference: PathInput | None = None,
    is_input_sam: bool = False,
    *,
    prefer_sambamba: bool = True,
) -> list[str]:
    """Build a view command, preferring sambamba for BAM when allowed."""
    if prefer_sambamba and fmt == "BAM" and not reference and _use_sambamba():
        cmd = ["sambamba", "view", "-t", threads, "-f", "bam"]
        if is_input_sam:
            cmd += ["-S"]
        return cmd

    cmd = ["samtools", "view", "-@", threads]
    if fmt == "CRAM":
        cmd += ["-O", "CRAM"]
    elif fmt == "BAM":
        cmd += ["-b"]
    if reference:
        # Also decodes CRAM input with it.
        cmd += ["-T", fspath(reference)]

    return cmd
