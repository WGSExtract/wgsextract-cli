"""Bounded facts shared by Library inventory, preflight and safe VCF copying."""

import argparse
import gzip
import os
import re
import stat
import zlib
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple, Protocol

from .alignment.splice import BGZF_EOF
from .artifact_facts import HeaderLimit, _gzip_reader, _text_header
from .paths import dataless_read_refused, file_generation
from .variant_integrity import VariantProblem

COPY_BYTES = 16 << 20
# daemon/internal/library/scanner.go:vcfCopyMaxCompressedBytes
_COPY_COMPRESSED_BYTES = COPY_BYTES + (COPY_BYTES >> 6) + (64 << 10)
HEADER_BYTES = 16 << 20
COPY_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz")
_SORT_OUTPUT_SUFFIXES = (
    (".g.vcf.gz", "_sorted.g.vcf.gz"),
    (".g.vcf.bgz", "_sorted.g.vcf.gz"),
    (".g.vcf", "_sorted.g.vcf.gz"),
    (".gvcf.gz", "_sorted.gvcf.gz"),
    (".gvcf.bgz", "_sorted.gvcf.gz"),
    (".gvcf", "_sorted.gvcf.gz"),
    (".vcf.gz", "_sorted.vcf.gz"),
    (".vcf.bgz", "_sorted.vcf.gz"),
    (".vcf", "_sorted.vcf.gz"),
    (".bcf", "_sorted.vcf.gz"),
)
SORT_SUFFIXES = tuple(suffix for suffix, _ in _SORT_OUTPUT_SUFFIXES)
_DEFAULT_SORT_MAX_BYTES = 768 << 20
_DEFAULT_SORT_MIN_BYTES = 64 << 20
_MIN_EXPLICIT_SORT_BYTES = 1 << 20
COPY_NAMES_TAKEN = (
    "Other files or indexes already use this file's compressed and sorted copy names, "
    "and none could be confirmed as a copy of it. Move or rename them to make a new copy."
)
FOLDER_NOT_WRITABLE = "The file's folder isn't writable."
COPY_NOT_ALLOWED = (
    "The compressed copy's location isn't allowed for writes by this app."
)
SORTED_COPY_NOT_ALLOWED = (
    "The sorted copy's location isn't allowed for writes by this app."
)
UNSORTED_VCF = "This VCF isn't sorted by position within contiguous contig blocks. Sort it before making an indexed copy."
_COLUMNS = ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]
_GZIP_UNVERIFIED = VariantProblem(
    "variant_not_indexable",
    "The gzip stream's integrity could not be verified by the bounded repair check.",
)
GZIP_CHECK_DEFERRED = VariantProblem(
    "variant_not_indexable",
    "This gzip VCF can be checked and converted to BGZF in a job.",
)


class VcfHeader(NamedTuple):
    text: str | None = None
    plain: bool = False
    problem: str | None = None


def probe_vcf_header(path: Path) -> VcfHeader:
    try:
        with path.open("rb") as stream:
            magic = stream.read(2)
        if not magic:
            return VcfHeader(problem="This file is empty (0 bytes).")
        header = _text_header(path, HEADER_BYTES)
    except HeaderLimit:
        return VcfHeader(problem="The VCF header exceeds the 16 MiB inspection limit.")
    except (OSError, EOFError, ValueError, zlib.error) as error:
        if dataless_read_refused(error):
            raise
        return VcfHeader(
            problem="The VCF header could not be read. Check the original file."
        )
    lines = header.splitlines() if header else []
    if (
        not lines
        or not re.fullmatch(r"##fileformat=VCFv[0-9]+\.[0-9]+", lines[0])
        or not lines[-1].startswith("#CHROM\t")
    ):
        return VcfHeader(
            problem="This isn't a complete VCF: it has no header line (##fileformat / #CHROM). It may be an excerpt."
        )
    columns = lines[-1].split("\t")
    if columns[:8] != _COLUMNS or (
        len(columns) > 8
        and (len(columns) < 10 or columns[8] != "FORMAT" or not all(columns[9:]))
    ):
        return VcfHeader(problem="The VCF header has an invalid column list.")
    return VcfHeader(header, magic != b"\x1f\x8b")


def copy_destination(path: Path) -> Path:
    for suffix in COPY_SUFFIXES[1:]:
        if path.name.lower().endswith(suffix):
            return path.with_name(f"{path.name[: -len(suffix)]}_bgzf.vcf.gz")
    return path.with_name(path.name + ".gz")


def sort_destination(path: Path) -> Path:
    lower = path.name.lower()
    for suffix, out_suffix in _SORT_OUTPUT_SUFFIXES:
        if lower.endswith(suffix):
            return path.with_name(f"{path.name[: -len(suffix)]}{out_suffix}")
    return path.with_name(f"{path.stem}_sorted.vcf.gz")


def gzip_copy_problem(
    path: Path, stamp: tuple[int, ...] | None = None
) -> VariantProblem | None:
    """Offer a BGZF copy only after verifying an ordinary gzip stream."""
    try:
        generation = stamp if stamp is not None else file_generation(path)
        problem = _gzip_copy_problem(path, generation)
        return problem if file_generation(path) == generation else _GZIP_UNVERIFIED
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return _GZIP_UNVERIFIED


@lru_cache(maxsize=256)
def _gzip_copy_problem(path: Path, stamp: tuple[int, ...]) -> VariantProblem | None:
    if stamp[2] > COPY_BYTES:
        return GZIP_CHECK_DEFERRED
    remaining = COPY_BYTES
    try:
        with path.open("rb") as source, _gzip_reader(source, COPY_BYTES) as stream:
            # Reading through EOF checks CRC and ISIZE for every gzip member.
            while block := stream.read(min(1 << 20, remaining + 1)):
                remaining -= len(block)
                if remaining < 0:
                    return GZIP_CHECK_DEFERRED
    except (EOFError, gzip.BadGzipFile, zlib.error):
        return VariantProblem(
            "variant_truncated",
            "This compressed file is cut off or damaged. Get a fresh copy from where it came from.",
        )
    return None


class _LineReader(Protocol):
    def readline(self, size: int = -1, /) -> bytes: ...


def _scan_order(stream: _LineReader, limit: int) -> str | None:
    seen: set[bytes] = set()
    current: bytes | None = None
    previous = 0
    remaining = limit
    while line := stream.readline(remaining + 1):
        remaining -= len(line)
        if remaining < 0:
            return None
        if line.startswith(b"#") or not line.strip():
            continue
        contig, _, rest = line.partition(b"\t")
        position, separator, _ = rest.partition(b"\t")
        if not contig or not separator or not position.isdigit() or len(position) > 20:
            return "This VCF contains a record with an invalid position. Review it before making an indexed copy."
        pos = int(position)
        if contig != current:
            if contig in seen:
                return UNSORTED_VCF
            seen.add(contig)
            current, previous = contig, pos
        elif pos < previous:
            return UNSORTED_VCF
        else:
            previous = pos
    return None


@lru_cache(maxsize=256)
def vcf_order_problem(
    path: Path, _stamp: tuple[int, ...], *, compressed: bool = False
) -> str | None:
    """Check small inputs early; indexing checks the complete staged copy."""
    if _stamp[2] > COPY_BYTES:
        return None
    try:
        if compressed:
            try:
                with (
                    path.open("rb") as source,
                    _gzip_reader(source, COPY_BYTES) as stream,
                ):
                    return _scan_order(stream, COPY_BYTES)
            except (EOFError, gzip.BadGzipFile, zlib.error):
                return None
        with path.open("rb") as stream:
            return _scan_order(stream, COPY_BYTES)
    except OSError as error:
        # A refusal can clear without changing the file stamp; don't cache it.
        if dataless_read_refused(error):
            raise
        return "The VCF could not be read to check its sort order."


def copy_order_problem(path: Path, _stamp: tuple[int, ...]) -> str | None:
    """Check small plain VCFs early; indexing checks the complete staged copy."""
    return vcf_order_problem(path, _stamp, compressed=False)


def new_copy_disk_components(path: Path) -> dict[str, int] | None:
    with path.open("rb") as stream:
        if stream.read(2) == b"\x1f\x8b":
            return None  # gzip ISIZE wraps at 4 GiB and covers only the final member.
    size = path.stat().st_size
    # Allow for incompressible blocks and a separate index in the staging directory.
    return {
        "output": size + (size >> 6) + (64 << 10),
        "indexes": (size >> 2) + (1 << 20),
    }


def sort_disk_components(path: Path) -> dict[str, int] | None:
    with path.open("rb") as stream:
        if stream.read(2) == b"\x1f\x8b":
            return None
    size = path.stat().st_size
    return {
        "output": size + (size >> 6) + (64 << 10),
        "indexes": (size >> 2) + (1 << 20),
        "temporary": size + (64 << 10),
    }


def vcf_sort_memory_bytes(memory_arg: str | None) -> int:
    from wgsextract_cli.core.alignment.memory import total_memory
    from wgsextract_cli.core.alignment.samtools_commands import parse_memory
    from wgsextract_cli.core.utils import UsageError

    ram = total_memory()
    cap = max(_MIN_EXPLICIT_SORT_BYTES, ram // 2)
    if memory_arg is None or str(memory_arg).strip().lower() == "auto":
        default = min(_DEFAULT_SORT_MAX_BYTES, max(_DEFAULT_SORT_MIN_BYTES, ram // 4))
        return min(default, cap)
    try:
        amount, unit = parse_memory(str(memory_arg))
    except ValueError as error:
        raise UsageError(str(error)) from None
    if amount <= 0:
        raise UsageError(f"Invalid memory value: {memory_arg}")
    requested = int(amount * (1024**3 if unit == "G" else 1024**2))
    return max(_MIN_EXPLICIT_SORT_BYTES, min(requested, cap))


def vcf_sort_memory(memory_arg: str | None) -> str:
    mib = max(1, vcf_sort_memory_bytes(memory_arg) // (1024**2))
    return f"{mib}M"


def copy_companions(destination: Path) -> tuple[Path, ...]:
    return tuple(
        candidate
        for ext in (".tbi", ".csi")
        for candidate in (
            destination.with_name(destination.name + ext),
            destination.with_suffix(ext),
        )
    )


def copy_conflict(destination: Path) -> str | None:
    if os.path.lexists(destination):
        return "A compressed file with this name already exists. It won't be replaced."
    if any(os.path.lexists(candidate) for candidate in copy_companions(destination)):
        return (
            "An existing index uses the compressed copy's name. It won't be replaced."
        )
    return None


def verified_compressed_copy(path: Path, allows: Callable[[Path], bool]) -> Path | None:
    """The BGZF copy beside plain VCF ``path`` whose decompressed bytes equal it, or None.

    ``allows`` says whether this app may read a path. Both must be regular files, not
    symlinks, within the same limits as
    daemon/internal/library/scanner.go:compareLocalVCFCopy (#2888). As in the native
    relateVCFCopies, the copy also needs the BGZF end marker and an index state of
    present or missing, never stale.
    """
    from ._bgzf_magic import is_bgzf_stream
    from .paths import is_cloud_offline_path

    copy = copy_destination(path)
    if copy == path or not allows(copy):
        return None
    try:
        source_info, copy_info = os.lstat(path), os.lstat(copy)
        if not (stat.S_ISREG(source_info.st_mode) and stat.S_ISREG(copy_info.st_mode)):
            return None
        if not (
            0 < source_info.st_size <= COPY_BYTES
            and 0 < copy_info.st_size <= _COPY_COMPRESSED_BYTES
        ):
            return None
        if is_cloud_offline_path(path) or is_cloud_offline_path(copy):
            return None
        if _copy_index_stale(copy, copy_info.st_mtime_ns, allows):
            return None
        before = file_generation(path), file_generation(copy)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with (
            open(os.open(path, flags), "rb") as source,
            open(os.open(copy, flags), "rb") as packed,
        ):
            opened = (os.fstat(source.fileno()), os.fstat(packed.fileno()))
            if [(info.st_dev, info.st_ino) for info in opened] != [
                (info.st_dev, info.st_ino) for info in (source_info, copy_info)
            ] or not is_bgzf_stream(packed):
                return None
            packed.seek(-len(BGZF_EOF), os.SEEK_END)
            if packed.read(len(BGZF_EOF)) != BGZF_EOF:
                return None
            packed.seek(0)
            with _gzip_reader(packed, COPY_BYTES) as stream:
                remaining = source_info.st_size
                while remaining > 0:
                    want = min(1 << 20, remaining)
                    left = source.read(want)
                    if len(left) != want or stream.read(want) != left:
                        return None
                    remaining -= want
                # Reading to EOF checks every member's CRC and length.
                if source.read(1) or stream.read(1):
                    return None
        if (file_generation(path), file_generation(copy)) != before:
            return None
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        return None
    return copy


def _copy_index_stale(
    copy: Path, copy_mtime_ns: int, allows: Callable[[Path], bool]
) -> bool:
    """daemon/internal/library/hts_inspect.go:evaluateIndexReadiness: among the
    regular, non-link indexes beside the copy, none is as new as the copy."""
    found = fresh = False
    for index in copy_companions(copy):
        if not allows(index):
            continue
        try:
            info = os.lstat(index)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            found = True
            fresh = fresh or info.st_mtime_ns >= copy_mtime_ns
    return found and not fresh


def compressed_copy_in_use(copy: Path) -> str:
    return f"{copy.name} is a compressed copy of this file. Use that copy instead."


def ftdna_pipe_mode(args: argparse.Namespace) -> bool:
    return (
        getattr(args, "vcf_cmd", None) == "repair"
        and getattr(args, "source", None) == "ftdna"
        and not {"input", "vcf_input"}.intersection(
            getattr(args, "_explicit_dests", ())
        )
    )


def sort_conflict(destination: Path) -> str | None:
    if os.path.lexists(destination):
        return "A sorted file with this name already exists. It won't be replaced."
    if any(os.path.lexists(candidate) for candidate in copy_companions(destination)):
        return "An existing index uses the sorted copy's name. It won't be replaced."
    return None


def copy_refusal(destination: Path) -> str | None:
    """Why ``vcf compress --new-copy`` refuses to write ``destination``; its preflight uses this."""
    if problem := copy_conflict(destination):
        return problem
    return None if os.access(destination.parent, os.W_OK) else FOLDER_NOT_WRITABLE


def sorted_copy_refusal(destination: Path) -> str | None:
    """Why ``vcf sort --new-copy`` refuses to write ``destination``; its preflight uses this."""
    if problem := sort_conflict(destination):
        return problem
    return None if os.access(destination.parent, os.W_OK) else FOLDER_NOT_WRITABLE


def _writes_allowed(destination: Path, allows: Callable[[Path], bool]) -> bool:
    return all(allows(item) for item in (destination, *copy_companions(destination)))


def sorted_copy_plan(path: Path, allows: Callable[[Path], bool]) -> str | None:
    """Why a sorted copy of ``path`` can't be offered, or None when ``vcf sort --new-copy`` will run.

    Matches daemon/internal/library/vcf_readiness.go:applyVCFSortReadiness.
    """
    destination = sort_destination(path)
    if not _writes_allowed(destination, allows):
        return SORTED_COPY_NOT_ALLOWED
    return sorted_copy_refusal(destination)


def copy_conflict_repair(
    path: Path, allows: Callable[[Path], bool]
) -> tuple[str | None, bool]:
    """Return the blocker for a plain VCF's quick copy and whether a sorted copy can be made instead.

    ``allows`` says whether this app may write a path. Library readiness offers only a fix
    whose preflight passes (#2888); this matches
    daemon/internal/library/vcf_readiness.go:applyVCFCopyConflictReadiness.
    """
    copy = copy_destination(path)
    if not _writes_allowed(copy, allows):
        return COPY_NOT_ALLOWED, False
    conflict = copy_conflict(copy)
    if conflict is None:
        return copy_refusal(copy), False
    destination = sort_destination(path)
    if not _writes_allowed(destination, allows):
        return conflict, False
    if sort_conflict(destination) is not None:
        return COPY_NAMES_TAKEN, False
    if problem := sorted_copy_refusal(destination):
        return problem, False
    return conflict, True
