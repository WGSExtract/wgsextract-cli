"""Fast verification for BAM/CRAM and VCF/gVCF/BCF companion indexes.

Validates regular-file identity (pinned FDs with O_NOFOLLOW), file integrity,
full binary index structure (including BAI/TBI linear offsets and CRAM container
coverage), independent sequential sampling from the main data file, and bounded
random-access seeks across up to three contigs (first, middle, last). When valid
and older than the main file, optionally advances the pinned index FD's
modification time without rebuilding it.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import io
import os
import queue
import re
import stat
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from wgsextract_cli.core import execution_context
from wgsextract_cli.core.alignment._index_sidecars import alignment_format
from wgsextract_cli.core.artifact_facts import header_lengths
from wgsextract_cli.core.artifact_records import index_paths
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.process_registry import (
    close_pipes,
    proc_registry,
    terminate_trees,
)
from wgsextract_cli.core.utils import popen
from wgsextract_cli.core.variant_integrity import variant_end_problem

_MAX_INDEX_INSPECT_BYTES = 64 << 20
_MAX_CRAI_DECOMPRESSED_BYTES = 64 << 20
_MAX_CRAI_ROWS = 2_000_000
_MAX_CRAM_CONTAINERS = 50_000
_MAX_BGZF_OFFSET_CHECKS = 4096
_PROBE_RECORD_LIMIT = 10
_INDEPENDENT_SAMPLE_LIMIT = 10
_NEAR_END_WINDOW = 5_000_000
_DEFAULT_PROBE_TIMEOUT_SEC = 30.0
_CONTIG_ID_RE = re.compile(r"^##contig=<[^>]*\bID=([^,>]+)", re.MULTILINE)
_STALE_MTIME_WARNING = "index file is older than the data file"
_BROKEN_PIPE_HINTS = (
    "broken pipe",
    "epipe",
    "failed to write",
    "write failed",
    "error writing",
    "close failed",
)


@dataclass(frozen=True)
class IndexVerificationResult:
    """Outcome of verifying a companion index file."""

    valid: bool | None
    index_path: Path | None
    contigs_sampled: int
    timestamp_refreshed: bool
    inconclusive: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class _FileIdentity:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    atime_ns: int

    @classmethod
    def from_stat(cls, st: os.stat_result) -> _FileIdentity:
        return cls(
            dev=st.st_dev,
            ino=st.st_ino,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            atime_ns=st.st_atime_ns,
        )

    def same_version(self, other: _FileIdentity) -> bool:
        return (
            self.dev == other.dev
            and self.ino == other.ino
            and self.size == other.size
            and self.mtime_ns == other.mtime_ns
        )


def _pick_sample_indices(count: int) -> list[int]:
    """Select up to 3 representative indices: first, middle, and last."""
    if count <= 0:
        return []
    if count <= 3:
        return list(range(count))
    return sorted({0, count // 2, count - 1})


def _htslib_error_lines(stderr_text: str, *, truncated_early: bool = False) -> str:
    """Return non-benign htslib diagnostic lines, filtering stale-mtime warnings."""
    errors: list[str] = []
    for raw in stderr_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        lower = line.lower()
        if _STALE_MTIME_WARNING in lower:
            continue
        if truncated_early and any(hint in lower for hint in _BROKEN_PIPE_HINTS):
            continue
        errors.append(line)
    return "\n".join(errors)


def _format_sam_region(
    contig: str, start: int | None = None, end: int | None = None
) -> str:
    escaped = f"{{{contig}}}" if ":" in contig else contig
    if start is not None and end is not None:
        return f"{escaped}:{start}-{end}"
    return escaped


def _open_regular_nofollow(
    path: Path, *, require_single_link: bool = False
) -> tuple[int | None, _FileIdentity | None, str | None]:
    """Open ``path`` with O_NOFOLLOW and verify it is a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        linfo = path.lstat()
    except FileNotFoundError:
        return None, None, f"{path.name} does not exist."
    except OSError as exc:
        return None, None, f"Could not inspect {path.name}: {exc}"
    if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
        return (
            None,
            None,
            f"{path.name} is a symbolic link or not a regular file.",
        )
    if require_single_link and linfo.st_nlink != 1:
        return (
            None,
            None,
            f"{path.name} has multiple hard links and cannot be safely verified in place.",
        )
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, f"{path.name} is a symbolic link."
        return None, None, f"{path.name} is not readable: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None, None, f"{path.name} is not a regular file."
        if require_single_link and st.st_nlink != 1:
            os.close(fd)
            return (
                None,
                None,
                f"{path.name} has multiple hard links and cannot be safely verified in place.",
            )
        return fd, _FileIdentity.from_stat(st), None
    except OSError as exc:
        os.close(fd)
        return None, None, f"Could not inspect {path.name}: {exc}"


@contextlib.contextmanager
def _pinned_pair(
    main_path: Path, index_path: Path
) -> Iterator[
    tuple[
        int | None,
        _FileIdentity | None,
        int | None,
        _FileIdentity | None,
        str | None,
    ]
]:
    """Hold open FDs for both the data file and its companion index."""
    main_fd, main_id, main_err = _open_regular_nofollow(
        main_path, require_single_link=False
    )
    if main_err is not None or main_fd is None or main_id is None:
        yield None, None, None, None, main_err
        return
    index_fd, index_id, index_err = _open_regular_nofollow(
        index_path, require_single_link=True
    )
    if index_err is not None or index_fd is None or index_id is None:
        os.close(main_fd)
        yield None, None, None, None, index_err
        return
    try:
        yield main_fd, main_id, index_fd, index_id, None
    finally:
        with contextlib.suppress(OSError):
            os.close(index_fd)
        with contextlib.suppress(OSError):
            os.close(main_fd)


def _identities_unchanged(
    main_path: Path,
    main_fd: int,
    main_id: _FileIdentity,
    index_path: Path,
    index_fd: int,
    index_id: _FileIdentity,
) -> bool:
    """Confirm neither the pinned FDs nor their directory entries changed."""
    try:
        main_fd_now = _FileIdentity.from_stat(os.fstat(main_fd))
        index_fd_now = _FileIdentity.from_stat(os.fstat(index_fd))
        main_path_st = main_path.lstat()
        index_path_st = index_path.lstat()
    except OSError:
        return False
    if not (
        stat.S_ISREG(main_path_st.st_mode)
        and stat.S_ISREG(index_path_st.st_mode)
        and index_path_st.st_nlink == 1
    ):
        return False
    main_path_now = _FileIdentity.from_stat(main_path_st)
    index_path_now = _FileIdentity.from_stat(index_path_st)
    return (
        main_id.same_version(main_fd_now)
        and main_id.same_version(main_path_now)
        and index_id.same_version(index_fd_now)
        and index_id.same_version(index_path_now)
    )


def _pread_all(fd: int, offset: int, size: int) -> bytes:
    """Read up to ``size`` bytes at ``offset`` from ``fd`` without mutating seek."""
    pread = getattr(os, "pread", None)
    if callable(pread):
        return bytes(pread(fd, size, offset))
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def _read_bounded_fd(
    fd: int, max_bytes: int, *, compressed: bool
) -> tuple[bytes | None, bool, str | None]:
    """Read up to ``max_bytes`` from ``fd`` (optionally gzip-decompressed).

    Returns ``(data, limit_exceeded, error)``.
    """
    dup_fd = os.dup(fd)
    try:
        os.lseek(dup_fd, 0, os.SEEK_SET)
        raw_stream = os.fdopen(dup_fd, "rb", closefd=True)
    except BaseException:
        os.close(dup_fd)
        raise
    try:
        with raw_stream:
            if not compressed:
                data = raw_stream.read(max_bytes + 1)
                if len(data) > max_bytes:
                    return None, True, None
                return data, False, None
            with gzip.GzipFile(fileobj=raw_stream, mode="rb") as gz:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = gz.read(min(65536, max_bytes + 1 - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        return None, True, None
                    chunks.append(chunk)
                return b"".join(chunks), False, None
    except (OSError, EOFError, zlib.error) as exc:
        return None, False, f"Could not decompress index: {exc}"


class _BinaryReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.at = 0

    def take(self, fmt: str) -> tuple[int, ...]:
        size = struct.calcsize(fmt)
        if self.at + size > len(self.data):
            raise ValueError("Unexpected end of index data")
        values = struct.unpack_from(fmt, self.data, self.at)
        self.at += size
        return values

    def count(self, item_size: int = 1) -> int:
        (value,) = self.take("<i")
        if value < 0 or self.at + value * item_size > len(self.data):
            raise ValueError(f"Index count {value} out of bounds")
        return value

    def section(self, length: int) -> bytes:
        if length < 0 or self.at + length > len(self.data):
            raise ValueError("Index section out of bounds")
        raw = self.data[self.at : self.at + length]
        self.at += length
        return raw


@dataclass(frozen=True)
class _BinaryIndexSummary:
    contig_count: int
    contig_names: tuple[str, ...] | None
    non_empty_contig_indices: frozenset[int]


def _inspect_binary_index(
    main_fd: int,
    main_size: int,
    index_fd: int,
    kind: Literal["bam", "vcf", "bcf"],
    header: str,
    *,
    max_bytes: int = _MAX_INDEX_INSPECT_BYTES,
) -> tuple[
    Literal["valid", "invalid", "inconclusive"],
    _BinaryIndexSummary | None,
    str | None,
]:
    """Validate BAI/TBI/CSI binary structure, linear offsets, and BGZF block targets."""
    prefix = _pread_all(index_fd, 0, 4)
    if len(prefix) < 4:
        return "invalid", None, "Index file is truncated or empty."
    compressed = prefix != b"BAI\x01"
    data, limit_exceeded, read_err = _read_bounded_fd(
        index_fd, max_bytes, compressed=compressed
    )
    if limit_exceeded:
        return (
            "inconclusive",
            None,
            "Index exceeds the bounded verification size limit; rebuild the index instead.",
        )
    if read_err is not None or data is None:
        return "invalid", None, read_err or "Could not read index data."

    magic = data[:4]
    if magic not in (b"BAI\x01", b"TBI\x01", b"CSI\x01"):
        return "invalid", None, "Unrecognized index file header."

    reader = _BinaryReader(data)
    reader.at = 4
    names: tuple[str, ...] | None = None
    non_empty_indices: set[int] = set()
    all_offsets: set[int] = set()
    required_offsets: set[int] = set()

    try:
        if magic == b"BAI\x01":
            if kind != "bam":
                return "invalid", None, "BAI index cannot be used for variant files."
            count = reader.count(8)
            csi = False
            pseudo = 37450
        elif magic == b"TBI\x01":
            if kind != "vcf":
                return "invalid", None, "TBI index can only be used for BGZF VCF files."
            count = reader.count(8)
            reader.take("<6i")
            raw_names = reader.section(reader.count())
            names = tuple(n.decode("utf-8") for n in raw_names.split(b"\0") if n)
            if len(names) != count:
                return (
                    "invalid",
                    None,
                    "TBI contig name count does not match reference count.",
                )
            csi = False
            pseudo = 37450
        else:
            _shift, depth = reader.take("<2i")
            if not 0 <= depth <= 64:
                return "invalid", None, f"CSI depth {depth} out of bounds."
            aux_raw = reader.section(reader.count())
            if len(aux_raw) >= 28:
                aux = _BinaryReader(aux_raw)
                aux.at = 24
                raw_names = aux.section(aux.count())
                names = tuple(n.decode("utf-8") for n in raw_names.split(b"\0") if n)
            count = reader.count(4)
            csi = True
            pseudo = ((1 << (3 * depth + 3)) - 1) // 7 + 1

        for ref_idx in range(count):
            contig_offsets: list[int] = []
            n_bin = reader.count(16 if csi else 8)
            for _ in range(n_bin):
                (bin_id,) = reader.take("<I")
                if csi:
                    (loffset,) = reader.take("<Q")
                    if bin_id != pseudo and loffset > 0:
                        contig_offsets.append(loffset >> 16)
                n_chunk = reader.count(16)
                chunks = reader.take(f"<{2 * n_chunk}Q")
                if bin_id != pseudo and n_chunk > 0:
                    non_empty_indices.add(ref_idx)
                    for virtual in chunks:
                        contig_offsets.append(virtual >> 16)
            if not csi:
                n_intv = reader.count(8)
                if n_intv > 0:
                    linear = reader.take(f"<{n_intv}Q")
                    for virtual in linear:
                        if virtual > 0:
                            contig_offsets.append(virtual >> 16)
            if contig_offsets:
                min_off = min(contig_offsets)
                max_off = max(contig_offsets)
                if max_off > main_size:
                    return (
                        "invalid",
                        None,
                        "Index contains BGZF offsets past the end of the file.",
                    )
                required_offsets.add(min_off)
                required_offsets.add(max_off)
                all_offsets.update(contig_offsets)

        remaining = len(data) - reader.at
        if remaining not in (0, 8):
            return "invalid", None, "Index has unexpected trailing bytes."
    except (ValueError, UnicodeDecodeError, struct.error) as exc:
        return "invalid", None, f"Corrupt index structure: {exc}"

    # Verify contig consistency against the file header.
    declared = set(header_lengths(header)) | set(_CONTIG_ID_RE.findall(header))
    if kind in ("bam", "bcf") and declared and count != len(declared):
        return (
            "invalid",
            None,
            "Index contig count does not match the file header.",
        )
    if names is not None and declared and not set(names) <= declared:
        return (
            "invalid",
            None,
            "Index lists contigs not declared in the file header.",
        )

    # Check every contig's first & last offset plus a broad spread across all offsets.
    sorted_offsets = sorted(off for off in all_offsets if off < main_size)
    check_set = {off for off in required_offsets if off < main_size}
    if len(sorted_offsets) <= _MAX_BGZF_OFFSET_CHECKS:
        check_set.update(sorted_offsets)
    elif sorted_offsets:
        step = max(1, len(sorted_offsets) // _MAX_BGZF_OFFSET_CHECKS)
        check_set.update(sorted_offsets[::step])
        check_set.add(sorted_offsets[-1])

    for offset in sorted(check_set):
        try:
            block_hdr = _pread_all(main_fd, offset, 4)
        except OSError as exc:
            return "invalid", None, f"Could not inspect BGZF block at {offset}: {exc}"
        if block_hdr != b"\x1f\x8b\x08\x04":
            return (
                "invalid",
                None,
                "Index offset does not point to a valid BGZF block in the file.",
            )

    return (
        "valid",
        _BinaryIndexSummary(
            contig_count=count,
            contig_names=names,
            non_empty_contig_indices=frozenset(non_empty_indices),
        ),
        None,
    )


def _unregister_proc(proc: subprocess.Popen[str]) -> None:
    """Synchronously unregister ``proc`` under whatever normalized key popen used."""
    with proc_registry._lock:
        keys = [k for k, procs in proc_registry.processes.items() if proc in procs]
    for key in keys:
        proc_registry.unregister_process(key, proc, wait_for_tree=False)


def _run_bounded_command(
    cmd: Sequence[str], *, timeout_sec: float = _DEFAULT_PROBE_TIMEOUT_SEC
) -> tuple[int, str, str, bool]:
    """Run ``cmd`` with a real monotonic deadline and guaranteed tree cleanup."""
    proc = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timed_out = False
    stdout = ""
    stderr = ""
    returncode = -1
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_sec)
            returncode = proc.returncode if proc.returncode is not None else -1
        except subprocess.TimeoutExpired:
            timed_out = True
            terminate_trees([proc])
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
    except BaseException:
        terminate_trees([proc])
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        raise
    finally:
        if proc.poll() is None:
            terminate_trees([proc])
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        close_pipes(proc)
        _unregister_proc(proc)
    return returncode, stdout, stderr, timed_out


def _probe_records(
    cmd: Sequence[str],
    *,
    contig_col: int,
    pos_col: int,
    expected_contig: str | None,
    max_records: int = _PROBE_RECORD_LIMIT,
    require_record: bool = True,
    strip_comments: bool = False,
    timeout_sec: float = _DEFAULT_PROBE_TIMEOUT_SEC,
) -> tuple[bool, str | None, list[tuple[str, int]], bool]:
    """Stream up to ``max_records`` records with a real deadline and full cleanup.

    Returns ``(ok, error_message, records, timed_out)``.
    """
    records: list[tuple[str, int]] = []
    truncated_early = False
    timed_out = False
    returncode = -1
    line_queue: queue.Queue[str | None] = queue.Queue(maxsize=max_records + 8)
    stop_reader = threading.Event()

    def _drain_stdout(stream: io.TextIOBase) -> None:
        try:
            for line in stream:
                if stop_reader.is_set():
                    break
                while not stop_reader.is_set():
                    try:
                        line_queue.put(line, timeout=0.05)
                        break
                    except queue.Full:
                        continue
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(queue.Full):
                line_queue.put(None, timeout=0.1)

    with tempfile.SpooledTemporaryFile(max_size=65536) as stderr_file:
        proc = popen(cmd, stdout=subprocess.PIPE, stderr=stderr_file, text=True)
        assert proc.stdout is not None
        reader_thread = execution_context.context_thread(
            target=_drain_stdout, args=(proc.stdout,), daemon=True
        )
        reader_thread.start()
        deadline = time.monotonic() + timeout_sec
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    line = line_queue.get(timeout=min(remaining, 0.25))
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    continue
                if line is None:
                    break
                if not line:
                    continue
                if strip_comments and line.startswith("#"):
                    continue
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) <= max(contig_col, pos_col):
                    return (
                        False,
                        "Unexpected malformed record during index probe.",
                        records,
                        False,
                    )
                rec_contig = fields[contig_col]
                if expected_contig is not None and rec_contig != expected_contig:
                    return (
                        False,
                        f"Index seek for {expected_contig} returned a record on {rec_contig}.",
                        records,
                        False,
                    )
                try:
                    rec_pos = int(fields[pos_col])
                except ValueError:
                    return (
                        False,
                        "Unexpected non-numeric coordinate during index probe.",
                        records,
                        False,
                    )
                records.append((rec_contig, rec_pos))
                if len(records) >= max_records:
                    truncated_early = True
                    break

            stop_reader.set()
            if timed_out or truncated_early:
                if proc.poll() is None:
                    terminate_trees([proc])
                with contextlib.suppress(subprocess.TimeoutExpired):
                    returncode = proc.wait(timeout=5)
            else:
                remaining = max(0.5, deadline - time.monotonic())
                try:
                    returncode = proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    terminate_trees([proc])
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
        except BaseException:
            stop_reader.set()
            terminate_trees([proc])
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            raise
        finally:
            stop_reader.set()
            if proc.poll() is None:
                terminate_trees([proc])
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            close_pipes(proc)
            reader_thread.join(timeout=1.0)
            _unregister_proc(proc)

        stderr_file.seek(0)
        stderr_text = stderr_file.read().decode("utf-8", errors="replace").strip()

    if timed_out:
        return False, "Index verification timed out before completing.", records, True

    error_lines = _htslib_error_lines(stderr_text, truncated_early=truncated_early)
    if error_lines:
        return False, error_lines, records, False
    if not truncated_early and returncode != 0:
        return (
            False,
            stderr_text or f"Tool exited with status {returncode}.",
            records,
            False,
        )
    if require_record and not records:
        target = expected_contig or "the file"
        return (
            False,
            f"Index reported records on {target}, but random-access query returned none.",
            records,
            False,
        )
    return True, None, records, False


def _refresh_index_mtime(
    main_path: Path,
    main_fd: int,
    main_id: _FileIdentity,
    index_path: Path,
    index_fd: int,
    index_id: _FileIdentity,
    *,
    touch: bool,
) -> tuple[bool, bool, str | None]:
    """Advance ``index_fd`` mtime past ``main_fd`` when stale, unchanged, and permitted.

    Returns ``(refreshed, changed_during_verify, note)``.
    """
    if not _identities_unchanged(
        main_path, main_fd, main_id, index_path, index_fd, index_id
    ):
        return (
            False,
            True,
            "The file or index changed during verification; timestamp was not updated.",
        )
    if index_id.mtime_ns >= main_id.mtime_ns or not touch:
        return False, False, None

    now_ns = time.time_ns()
    target_ns = (
        now_ns if now_ns >= main_id.mtime_ns else main_id.mtime_ns + 1_000_000_000
    )
    use_fd = os.utime in os.supports_fd

    def _apply_utime(ns_target: int) -> None:
        if use_fd:
            os.utime(index_fd, ns=(index_id.atime_ns, ns_target))
        else:
            if not _identities_unchanged(
                main_path, main_fd, main_id, index_path, index_fd, index_id
            ):
                raise RuntimeError("changed")
            os.utime(index_path, ns=(index_id.atime_ns, ns_target))

    try:
        _apply_utime(target_ns)
        if os.fstat(index_fd).st_mtime_ns < main_id.mtime_ns:
            _apply_utime(main_id.mtime_ns + 1_000_000_000)
        final_mtime_ns = os.fstat(index_fd).st_mtime_ns
    except RuntimeError:
        return (
            False,
            True,
            "The file or index changed during verification; timestamp was not updated.",
        )
    except PermissionError:
        return (
            False,
            False,
            "Index is valid, but its timestamp could not be updated "
            "(read-only filesystem or permission denied).",
        )
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return (
                False,
                False,
                "Index is valid, but its timestamp could not be updated "
                "(read-only filesystem or permission denied).",
            )
        return (
            False,
            False,
            f"Index is valid, but updating its timestamp failed: {exc}",
        )

    if final_mtime_ns < main_id.mtime_ns:
        return (
            False,
            False,
            "Index is valid, but the filesystem did not preserve a timestamp "
            "newer than the data file.",
        )
    return True, False, None


def _read_itf8(buf: bytes, pos: int) -> tuple[int, int]:
    b0 = buf[pos]
    if (b0 & 0x80) == 0:
        return b0, pos + 1
    if (b0 & 0xC0) == 0x80:
        return ((b0 & 0x3F) << 8) | buf[pos + 1], pos + 2
    if (b0 & 0xE0) == 0xC0:
        return ((b0 & 0x1F) << 16) | (buf[pos + 1] << 8) | buf[pos + 2], pos + 3
    if (b0 & 0xF0) == 0xE0:
        return (
            ((b0 & 0x0F) << 24)
            | (buf[pos + 1] << 16)
            | (buf[pos + 2] << 8)
            | buf[pos + 3],
            pos + 4,
        )
    val = (
        ((b0 & 0x0F) << 28)
        | (buf[pos + 1] << 20)
        | (buf[pos + 2] << 12)
        | (buf[pos + 3] << 4)
        | (buf[pos + 4] & 0x0F)
    )
    if val >= (1 << 31):
        val -= 1 << 32
    return val, pos + 5


def _read_ltf8(buf: bytes, pos: int) -> tuple[int, int]:
    b0 = buf[pos]
    if (b0 & 0x80) == 0:
        return b0, pos + 1
    n = 0
    mask = 0x80
    while mask and (b0 & mask):
        n += 1
        mask >>= 1
    if n == 8:
        return struct.unpack_from(">Q", buf, pos + 1)[0], pos + 9
    val = b0 & ((1 << (8 - n)) - 1)
    for i in range(1, n + 1):
        val = (val << 8) | buf[pos + i]
    return val, pos + n + 1


def _walk_cram_containers(
    main_fd: int, cram_size: int
) -> tuple[
    Literal["ok", "invalid", "inconclusive"],
    dict[int, tuple[int, int, int, int]] | None,
    str | None,
]:
    """Walk CRAM container headers on ``main_fd`` without decoding read payloads.

    Returns mapping ``container_offset -> (ref_id, start, span, num_records)``
    for all data containers (``num_records > 0``).
    """
    file_def = _pread_all(main_fd, 0, 26)
    if len(file_def) < 26 or file_def[:4] != b"CRAM":
        return "invalid", None, "File does not have a valid CRAM header."
    major = file_def[4]
    offset = 26
    containers: dict[int, tuple[int, int, int, int]] = {}
    seen = 0
    while offset < cram_size:
        seen += 1
        if seen > _MAX_CRAM_CONTAINERS:
            return (
                "inconclusive",
                None,
                "CRAM file exceeds the bounded container inspection limit; rebuild the index instead.",
            )
        hdr = _pread_all(main_fd, offset, 4096)
        if len(hdr) < 10:
            return "invalid", None, "Truncated CRAM container header."
        try:
            length = struct.unpack_from("<i", hdr, 0)[0]
            pos = 4
            ref_id, pos = _read_itf8(hdr, pos)
            if ref_id >= (1 << 31):
                ref_id -= 1 << 32
            start, pos = _read_itf8(hdr, pos)
            span, pos = _read_itf8(hdr, pos)
            num_records, pos = _read_itf8(hdr, pos)
            _, pos = _read_ltf8(hdr, pos)  # record counter
            _, pos = _read_ltf8(hdr, pos)  # bases
            _, pos = _read_itf8(hdr, pos)  # num_blocks
            num_landmarks, pos = _read_itf8(hdr, pos)
            if num_landmarks < 0:
                return "invalid", None, "CRAM container has negative landmark count."
            # Re-read a larger header buffer if a container has many landmarks.
            if pos + num_landmarks * 5 + 8 > len(hdr):
                hdr = _pread_all(main_fd, offset, pos + num_landmarks * 5 + 64)
            for _ in range(num_landmarks):
                _, pos = _read_itf8(hdr, pos)
            if major >= 3:
                pos += 4  # container header CRC32
        except (IndexError, struct.error):
            return "invalid", None, "Corrupt CRAM container header."
        if length < 0 or offset + pos + length > cram_size:
            return "invalid", None, "CRAM container extends past end of file."
        if num_records > 0:
            containers[offset] = (ref_id, start, span, num_records)
        next_offset = offset + pos + length
        if next_offset <= offset:
            return "invalid", None, "CRAM container offset did not advance."
        offset = next_offset
    return "ok", containers, None


@dataclass(frozen=True)
class _CraiSummary:
    slices_by_ref: dict[int, tuple[tuple[int, int], tuple[int, int]]]
    containers_by_offset: dict[int, set[int]]
    row_count: int


def _stream_crai_index(
    index_fd: int,
    cram_size: int,
    header_contigs: Sequence[str],
    *,
    max_bytes: int = _MAX_CRAI_DECOMPRESSED_BYTES,
    max_rows: int = _MAX_CRAI_ROWS,
) -> tuple[Literal["ok", "invalid", "inconclusive"], _CraiSummary | None, str | None]:
    """Stream and validate CRAI rows under explicit byte and row budgets."""
    prefix = _pread_all(index_fd, 0, 2)
    if not prefix:
        return "invalid", None, "CRAM index is empty or corrupt."
    compressed = prefix == b"\x1f\x8b"
    dup_fd = os.dup(index_fd)
    try:
        os.lseek(dup_fd, 0, os.SEEK_SET)
        raw_stream = os.fdopen(dup_fd, "rb", closefd=True)
    except BaseException:
        os.close(dup_fd)
        raise

    slices_by_ref: dict[int, tuple[tuple[int, int], tuple[int, int]]] = {}
    containers_by_offset: dict[int, set[int]] = {}
    contig_count = len(header_contigs)
    total_bytes = 0
    row_count = 0

    try:
        with raw_stream:
            byte_stream: io.BufferedIOBase | gzip.GzipFile = (
                gzip.GzipFile(fileobj=raw_stream, mode="rb")
                if compressed
                else raw_stream
            )
            try:
                while True:
                    raw_line = byte_stream.readline(16384)
                    if not raw_line:
                        break
                    total_bytes += len(raw_line)
                    if total_bytes > max_bytes:
                        return (
                            "inconclusive",
                            None,
                            "CRAM index exceeds the bounded decompressed size limit; rebuild the index instead.",
                        )
                    if len(raw_line) == 16384 and not raw_line.endswith(b"\n"):
                        return "invalid", None, "CRAM index contains an overlong line."
                    try:
                        line = raw_line.decode("ascii").strip()
                    except UnicodeDecodeError:
                        return "invalid", None, "CRAM index contains non-ASCII bytes."
                    if not line:
                        continue
                    row_count += 1
                    if row_count > max_rows:
                        return (
                            "inconclusive",
                            None,
                            "CRAM index exceeds the bounded row verification limit; rebuild the index instead.",
                        )
                    parts = line.split()
                    if len(parts) != 6:
                        return "invalid", None, "CRAM index has a malformed row."
                    try:
                        ref_id, start, span, container, offset, length = (
                            int(p) for p in parts
                        )
                    except ValueError:
                        return (
                            "invalid",
                            None,
                            "CRAM index contains non-numeric coordinates.",
                        )
                    if ref_id < -1 or ref_id >= contig_count:
                        return (
                            "invalid",
                            None,
                            f"CRAM index references contig id {ref_id} outside the file header.",
                        )
                    if min(container, offset, length) < 0:
                        return (
                            "invalid",
                            None,
                            "CRAM index contains negative offsets.",
                        )
                    if container + offset + length > cram_size:
                        return (
                            "invalid",
                            None,
                            "CRAM index points past the end of the CRAM file.",
                        )
                    containers_by_offset.setdefault(container, set()).add(ref_id)
                    if ref_id >= 0:
                        interval_start = max(1, start)
                        interval_end = max(
                            interval_start, interval_start + max(span, 1) - 1
                        )
                        interval = (interval_start, interval_end)
                        if ref_id not in slices_by_ref:
                            slices_by_ref[ref_id] = (interval, interval)
                        else:
                            slices_by_ref[ref_id] = (slices_by_ref[ref_id][0], interval)
            finally:
                if compressed:
                    byte_stream.close()
    except (OSError, EOFError, zlib.error) as exc:
        return "invalid", None, f"Could not read CRAM index: {exc}"

    return (
        "ok",
        _CraiSummary(
            slices_by_ref=slices_by_ref,
            containers_by_offset=containers_by_offset,
            row_count=row_count,
        ),
        None,
    )


def verify_alignment_index(
    path: Path,
    *,
    touch: bool = True,
    timeout_sec: float = _DEFAULT_PROBE_TIMEOUT_SEC,
    max_index_bytes: int = _MAX_INDEX_INSPECT_BYTES,
    max_crai_bytes: int = _MAX_CRAI_DECOMPRESSED_BYTES,
    max_crai_rows: int = _MAX_CRAI_ROWS,
) -> IndexVerificationResult:
    """Verify an existing BAM/CRAM companion index without rebuilding it."""
    fmt = alignment_format(path)
    if fmt is None:
        suffix = path.suffix.lower()
        fmt = "cram" if suffix == ".cram" else "bam"

    candidates = index_paths(path, fmt)
    if not candidates:
        return IndexVerificationResult(
            valid=False,
            index_path=None,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="Index file is missing.",
        )
    index_path = Path(candidates[0])

    with _pinned_pair(path, index_path) as (
        main_fd,
        main_id,
        index_fd,
        index_id,
        pin_err,
    ):
        if (
            pin_err is not None
            or main_fd is None
            or main_id is None
            or index_fd is None
            or index_id is None
        ):
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=pin_err or "Could not open file or index safely.",
            )

        # 1. Confirm main alignment EOF and header via samtools quickcheck.
        qc_rc, qc_out, qc_err, qc_timeout = _run_bounded_command(
            ["samtools", "quickcheck", "-v", "--", str(path)],
            timeout_sec=timeout_sec,
        )
        if qc_timeout:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                inconclusive=True,
                reason="samtools quickcheck timed out before completing.",
            )
        if qc_rc != 0:
            detail = (qc_err or qc_out).strip()
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=detail or "Alignment file failed samtools quickcheck.",
            )

        # 2. Read alignment header (works for CRAM without needing the reference).
        hdr_rc, hdr_out, hdr_err, hdr_timeout = _run_bounded_command(
            ["samtools", "view", "-H", "--no-PG", "--", str(path)],
            timeout_sec=timeout_sec,
        )
        if hdr_timeout:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                inconclusive=True,
                reason="Reading the alignment header timed out.",
            )
        if hdr_rc != 0 or not hdr_out.strip():
            detail = (hdr_err or hdr_out).strip()
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=detail or "Could not read alignment header.",
            )
        header = hdr_out
        sq_lengths = header_lengths(header)
        header_contigs = list(sq_lengths.keys())
        contig_to_idx = {name: idx for idx, name in enumerate(header_contigs)}

        contigs_sampled = 0
        if fmt == "cram":
            # Stream CRAI under explicit byte/row bounds.
            crai_status, crai, crai_err = _stream_crai_index(
                index_fd,
                main_id.size,
                header_contigs,
                max_bytes=max_crai_bytes,
                max_rows=max_crai_rows,
            )
            if crai_status == "inconclusive":
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason=crai_err,
                )
            if crai_status != "ok" or crai is None:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=crai_err or "CRAM index is invalid.",
                )

            # Walk CRAM container headers independently to verify every data container is indexed.
            walk_status, cram_containers, walk_err = _walk_cram_containers(
                main_fd, main_id.size
            )
            if walk_status == "inconclusive":
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason=walk_err,
                )
            if walk_status != "ok" or cram_containers is None:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=walk_err or "CRAM container headers are invalid.",
                )

            if cram_containers and crai.row_count == 0:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason="CRAM contains aligned records, but its CRAI index is empty.",
                )
            for container_offset, (
                ref_id,
                _start,
                _span,
                _nrec,
            ) in cram_containers.items():
                indexed_refs = crai.containers_by_offset.get(container_offset)
                if indexed_refs is None:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason="CRAM index is missing one or more data containers present in the CRAM file.",
                    )
                if ref_id >= 0 and ref_id not in indexed_refs:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason="CRAM index contig ID does not match the CRAM container header.",
                    )
            for crai_container_offset in crai.containers_by_offset:
                if crai_container_offset not in cram_containers:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason="CRAM index references a container offset not found in the CRAM file.",
                    )

            cram_opts = [
                "--input-fmt-option",
                "required_fields=0x001f",
                "--input-fmt-option",
                "ignore_md5=1",
            ]
            # Independent sequential sample directly from the CRAM (no region / no index).
            seq_ok, seq_err, seq_records, seq_timeout = _probe_records(
                ["samtools", "view", *cram_opts, "--", str(path)],
                contig_col=2,
                pos_col=3,
                expected_contig=None,
                max_records=_INDEPENDENT_SAMPLE_LIMIT,
                require_record=False,
                strip_comments=False,
                timeout_sec=timeout_sec,
            )
            if seq_timeout:
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason=seq_err,
                )
            if not seq_ok:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=seq_err or "Could not stream records directly from CRAM.",
                )
            mapped_seq = [
                (rname, pos) for rname, pos in seq_records if rname != "*" and pos > 0
            ]
            if mapped_seq:
                first_rname, first_pos = mapped_seq[0]
                ref_idx = contig_to_idx.get(first_rname)
                if ref_idx is None or ref_idx not in crai.slices_by_ref:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason=f"CRAM contains mapped reads on {first_rname}, but the index omits it.",
                    )
                point_region = _format_sam_region(first_rname, first_pos, first_pos)
                pt_ok, pt_err, _, pt_timeout = _probe_records(
                    ["samtools", "view", *cram_opts, "--", str(path), point_region],
                    contig_col=2,
                    pos_col=3,
                    expected_contig=first_rname,
                    require_record=True,
                    strip_comments=False,
                    timeout_sec=timeout_sec,
                )
                if pt_timeout:
                    return IndexVerificationResult(
                        valid=None,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        inconclusive=True,
                        reason=pt_err,
                    )
                if not pt_ok:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason=pt_err
                        or f"CRAM index failed to locate read at {point_region}.",
                    )
            elif crai.slices_by_ref:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason="CRAM contains no mapped reads, but its CRAI index lists mapped slices.",
                )

            non_empty_ids = list(crai.slices_by_ref.keys())
            sample_ids = [
                non_empty_ids[i] for i in _pick_sample_indices(len(non_empty_ids))
            ]
            for ref_id in sample_ids:
                contig = header_contigs[ref_id]
                first_interval, last_interval = crai.slices_by_ref[ref_id]
                intervals = (
                    [first_interval]
                    if first_interval == last_interval
                    else [first_interval, last_interval]
                )
                for start, end in intervals:
                    region = _format_sam_region(contig, start, end)
                    ok, err, _, timed_out = _probe_records(
                        ["samtools", "view", *cram_opts, "--", str(path), region],
                        contig_col=2,
                        pos_col=3,
                        expected_contig=contig,
                        require_record=True,
                        strip_comments=False,
                        timeout_sec=timeout_sec,
                    )
                    if timed_out:
                        return IndexVerificationResult(
                            valid=None,
                            index_path=index_path,
                            contigs_sampled=contigs_sampled,
                            timestamp_refreshed=False,
                            inconclusive=True,
                            reason=err,
                        )
                    if not ok:
                        return IndexVerificationResult(
                            valid=False,
                            index_path=index_path,
                            contigs_sampled=contigs_sampled,
                            timestamp_refreshed=False,
                            reason=err
                            or f"CRAM random-access probe failed on {region}.",
                        )
                contigs_sampled += 1
        else:
            # BAM: full binary structure & linear-offset inspection (never ignores size limits).
            bin_status, bin_summary, bin_err = _inspect_binary_index(
                main_fd,
                main_id.size,
                index_fd,
                "bam",
                header,
                max_bytes=max_index_bytes,
            )
            if bin_status == "inconclusive":
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason=bin_err,
                )
            if bin_status != "valid" or bin_summary is None:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=bin_err
                    or "Index offsets or contig table do not match the BAM file.",
                )

            idx_rc, idx_out, idx_stderr, idx_timeout = _run_bounded_command(
                ["samtools", "idxstats", "--", str(path)],
                timeout_sec=timeout_sec,
            )
            if idx_timeout:
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason="samtools idxstats timed out.",
                )
            idx_err = _htslib_error_lines(idx_stderr)
            if idx_rc != 0 or idx_err:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=idx_err
                    or (idx_stderr or idx_out).strip()
                    or "samtools idxstats failed.",
                )

            idx_contigs: list[str] = []
            mapped_by_contig: dict[str, int] = {}
            non_empty: list[tuple[str, int]] = []
            for raw in idx_out.splitlines():
                parts = raw.split("\t")
                if len(parts) != 4:
                    continue
                contig, length_s, mapped_s, _ = parts
                if contig == "*":
                    continue
                idx_contigs.append(contig)
                try:
                    length = int(length_s)
                    mapped = int(mapped_s)
                except ValueError:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason="Malformed idxstats output.",
                    )
                mapped_by_contig[contig] = mapped
                if mapped > 0:
                    non_empty.append((contig, length))
            if header_contigs and idx_contigs != header_contigs:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason="Index contig list does not match the BAM header.",
                )

            # Independent sequential sample directly from the main BAM (no index used).
            seq_ok, seq_err, seq_records, seq_timeout = _probe_records(
                ["samtools", "view", "--", str(path)],
                contig_col=2,
                pos_col=3,
                expected_contig=None,
                max_records=_INDEPENDENT_SAMPLE_LIMIT,
                require_record=False,
                strip_comments=False,
                timeout_sec=timeout_sec,
            )
            if seq_timeout:
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason=seq_err,
                )
            if not seq_ok:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=seq_err or "Could not stream records directly from BAM.",
                )
            mapped_seq = [
                (rname, pos) for rname, pos in seq_records if rname != "*" and pos > 0
            ]
            if mapped_seq:
                checked_rnames: set[str] = set()
                for rname, pos in mapped_seq:
                    ref_idx = contig_to_idx.get(rname)
                    if (
                        mapped_by_contig.get(rname, 0) <= 0
                        or ref_idx is None
                        or ref_idx not in bin_summary.non_empty_contig_indices
                    ):
                        return IndexVerificationResult(
                            valid=False,
                            index_path=index_path,
                            contigs_sampled=0,
                            timestamp_refreshed=False,
                            reason=f"Main BAM contains mapped reads on {rname}, but the index reports 0 mapped reads.",
                        )
                    if rname not in checked_rnames:
                        checked_rnames.add(rname)
                        point_region = _format_sam_region(rname, pos, pos)
                        pt_ok, pt_err, _, pt_timeout = _probe_records(
                            ["samtools", "view", "--", str(path), point_region],
                            contig_col=2,
                            pos_col=3,
                            expected_contig=rname,
                            require_record=True,
                            strip_comments=False,
                            timeout_sec=timeout_sec,
                        )
                        if pt_timeout:
                            return IndexVerificationResult(
                                valid=None,
                                index_path=index_path,
                                contigs_sampled=0,
                                timestamp_refreshed=False,
                                inconclusive=True,
                                reason=pt_err,
                            )
                        if not pt_ok:
                            return IndexVerificationResult(
                                valid=False,
                                index_path=index_path,
                                contigs_sampled=0,
                                timestamp_refreshed=False,
                                reason=pt_err
                                or f"BAM index failed to locate read at {point_region}.",
                            )
            elif non_empty:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason="Main BAM has no mapped reads, but the index reports mapped reads.",
                )

            sampled = [non_empty[i] for i in _pick_sample_indices(len(non_empty))]
            for contig, length in sampled:
                ok, err, recs, timed_out = _probe_records(
                    [
                        "samtools",
                        "view",
                        "--",
                        str(path),
                        _format_sam_region(contig),
                    ],
                    contig_col=2,
                    pos_col=3,
                    expected_contig=contig,
                    require_record=True,
                    strip_comments=False,
                    timeout_sec=timeout_sec,
                )
                if timed_out:
                    return IndexVerificationResult(
                        valid=None,
                        index_path=index_path,
                        contigs_sampled=contigs_sampled,
                        timestamp_refreshed=False,
                        inconclusive=True,
                        reason=err,
                    )
                if not ok:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=contigs_sampled,
                        timestamp_refreshed=False,
                        reason=err or f"BAM random-access probe failed on {contig}.",
                    )
                contig_first_pos = recs[0][1] if recs else None
                if length > 0 and (
                    contig_first_pos is None
                    or length > contig_first_pos + _PROBE_RECORD_LIMIT
                ):
                    tail_start = max(1, length - _NEAR_END_WINDOW)
                    tail_region = _format_sam_region(contig, tail_start, length)
                    tail_ok, tail_err, _, tail_timeout = _probe_records(
                        ["samtools", "view", "--", str(path), tail_region],
                        contig_col=2,
                        pos_col=3,
                        expected_contig=contig,
                        require_record=False,
                        strip_comments=False,
                        timeout_sec=timeout_sec,
                    )
                    if tail_timeout:
                        return IndexVerificationResult(
                            valid=None,
                            index_path=index_path,
                            contigs_sampled=contigs_sampled,
                            timestamp_refreshed=False,
                            inconclusive=True,
                            reason=tail_err,
                        )
                    if not tail_ok:
                        return IndexVerificationResult(
                            valid=False,
                            index_path=index_path,
                            contigs_sampled=contigs_sampled,
                            timestamp_refreshed=False,
                            reason=tail_err
                            or f"BAM tail random-access probe failed on {tail_region}.",
                        )
                contigs_sampled += 1

        refreshed, changed, refresh_note = _refresh_index_mtime(
            path, main_fd, main_id, index_path, index_fd, index_id, touch=touch
        )
        if changed:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=contigs_sampled,
                timestamp_refreshed=False,
                inconclusive=True,
                reason=refresh_note,
            )
        return IndexVerificationResult(
            valid=True,
            index_path=index_path,
            contigs_sampled=contigs_sampled,
            timestamp_refreshed=refreshed,
            reason=refresh_note,
        )


def verify_variant_index(
    path: Path,
    *,
    compression: str,
    touch: bool = True,
    timeout_sec: float = _DEFAULT_PROBE_TIMEOUT_SEC,
    max_index_bytes: int = _MAX_INDEX_INSPECT_BYTES,
) -> IndexVerificationResult:
    """Verify an existing VCF/gVCF/BCF companion index without rebuilding it."""
    if compression in ("plain", "gzip"):
        kind_desc = "uncompressed" if compression == "plain" else "gzip, not BGZF"
        return IndexVerificationResult(
            valid=False,
            index_path=None,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=f"{path.name} is {kind_desc} and cannot use an index.",
        )

    kind: Literal["bcf", "vcf"] = "bcf" if compression == "bcf" else "vcf"
    candidates = index_paths(path, kind)
    if not candidates:
        return IndexVerificationResult(
            valid=False,
            index_path=None,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="Index file is missing.",
        )
    index_path = Path(candidates[0])

    with _pinned_pair(path, index_path) as (
        main_fd,
        main_id,
        index_fd,
        index_id,
        pin_err,
    ):
        if (
            pin_err is not None
            or main_fd is None
            or main_id is None
            or index_fd is None
            or index_id is None
        ):
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=pin_err or "Could not open file or index safely.",
            )

        # 1. Confirm BGZF structure and clean EOF / last record integrity.
        if not is_bgzf(str(path)):
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason="File is not valid BGZF.",
            )
        if end_problem := variant_end_problem(path, vcf=kind != "bcf"):
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=end_problem.message,
            )

        # 2. Validate header integrity via bcftools view -h.
        hdr_rc, hdr_out, hdr_stderr, hdr_timeout = _run_bounded_command(
            ["bcftools", "view", "-h", "--no-version", "--", str(path)],
            timeout_sec=timeout_sec,
        )
        if hdr_timeout:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                inconclusive=True,
                reason="Reading the variant file header timed out.",
            )
        hdr_err = _htslib_error_lines(hdr_stderr)
        if hdr_rc != 0 or hdr_err or not hdr_out.strip():
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=hdr_err
                or (hdr_stderr or hdr_out).strip()
                or "Could not read variant file header.",
            )
        header = hdr_out
        sq_lengths = header_lengths(header)
        declared_contigs = set(sq_lengths) | set(_CONTIG_ID_RE.findall(header))

        # 3. Full binary index structure & linear-offset inspection.
        bin_status, bin_summary, bin_err = _inspect_binary_index(
            main_fd, main_id.size, index_fd, kind, header, max_bytes=max_index_bytes
        )
        if bin_status == "inconclusive":
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                inconclusive=True,
                reason=bin_err,
            )
        if bin_status != "valid" or bin_summary is None:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=bin_err
                or "Index offsets or contigs do not match the variant file.",
            )

        # 4. List indexed contigs and record counts via bcftools index -s.
        stats_rc, stats_out, stats_stderr, stats_timeout = _run_bounded_command(
            ["bcftools", "index", "-s", "--", str(path)],
            timeout_sec=timeout_sec,
        )
        if stats_timeout:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                inconclusive=True,
                reason="bcftools index -s timed out.",
            )
        stats_err = _htslib_error_lines(stats_stderr)
        if stats_rc != 0 or stats_err:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=stats_err
                or (stats_stderr or stats_out).strip()
                or "bcftools index -s failed.",
            )

        indexed_contigs: list[tuple[str, int, int | None]] = []
        indexed_by_name: dict[str, int | None] = {}
        for raw in stats_out.splitlines():
            parts = raw.split("\t")
            if len(parts) < 3:
                continue
            contig = parts[0]
            if declared_contigs and contig not in declared_contigs:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason=f"Index contains contig {contig!r} not declared in the file header.",
                )
            length = int(parts[1]) if parts[1].isdigit() else sq_lengths.get(contig, 0)
            count = int(parts[2]) if parts[2].isdigit() else None
            indexed_by_name[contig] = count
            if count is None or count > 0:
                indexed_contigs.append((contig, length, count))

        # 5. Independent sequential sample directly from the main VCF/BCF (no index).
        seq_ok, seq_err, seq_records, seq_timeout = _probe_records(
            ["bcftools", "view", "-H", "--", str(path)],
            contig_col=0,
            pos_col=1,
            expected_contig=None,
            max_records=_INDEPENDENT_SAMPLE_LIMIT,
            require_record=False,
            strip_comments=True,
            timeout_sec=timeout_sec,
        )
        if seq_timeout:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                inconclusive=True,
                reason=seq_err,
            )
        if not seq_ok:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=seq_err
                or "Could not stream records directly from variant file.",
            )
        if seq_records:
            checked_chroms: set[str] = set()
            for chrom, pos in seq_records:
                if chrom not in indexed_by_name or indexed_by_name[chrom] == 0:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=0,
                        timestamp_refreshed=False,
                        reason=f"Main file contains variant records on {chrom}, but the index omits or reports 0 records for it.",
                    )
                if chrom not in checked_chroms:
                    checked_chroms.add(chrom)
                    point_region = f"{chrom}:{pos}-{pos}"
                    pt_ok, pt_err, _, pt_timeout = _probe_records(
                        ["bcftools", "view", "-H", "--", str(path), point_region],
                        contig_col=0,
                        pos_col=1,
                        expected_contig=chrom,
                        require_record=True,
                        strip_comments=True,
                        timeout_sec=timeout_sec,
                    )
                    if pt_timeout:
                        return IndexVerificationResult(
                            valid=None,
                            index_path=index_path,
                            contigs_sampled=0,
                            timestamp_refreshed=False,
                            inconclusive=True,
                            reason=pt_err,
                        )
                    if not pt_ok:
                        return IndexVerificationResult(
                            valid=False,
                            index_path=index_path,
                            contigs_sampled=0,
                            timestamp_refreshed=False,
                            reason=pt_err
                            or f"Variant index failed to locate record at {point_region}.",
                        )
        elif indexed_contigs:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason="Main variant file has no records, but the index lists indexed contigs.",
            )

        # 6. Probe up to 3 indexed contigs (first, middle, last) via random access.
        sampled = [
            indexed_contigs[i] for i in _pick_sample_indices(len(indexed_contigs))
        ]
        contigs_sampled = 0
        for idx_in_sample, (contig, length, count) in enumerate(sampled):
            ok, err, recs, timed_out = _probe_records(
                ["bcftools", "view", "-H", "--", str(path), contig],
                contig_col=0,
                pos_col=1,
                expected_contig=contig,
                require_record=(count is not None and count > 0),
                strip_comments=True,
                timeout_sec=timeout_sec,
            )
            if timed_out:
                return IndexVerificationResult(
                    valid=None,
                    index_path=index_path,
                    contigs_sampled=contigs_sampled,
                    timestamp_refreshed=False,
                    inconclusive=True,
                    reason=err,
                )
            if not ok:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=contigs_sampled,
                    timestamp_refreshed=False,
                    reason=err or f"Variant random-access probe failed on {contig}.",
                )
            contig_first_pos = recs[0][1] if recs else None
            if (
                idx_in_sample == len(sampled) - 1
                and length > 0
                and (
                    contig_first_pos is None
                    or length > contig_first_pos + _PROBE_RECORD_LIMIT
                )
            ):
                tail_start = max(1, length - _NEAR_END_WINDOW)
                tail_region = f"{contig}:{tail_start}-{length}"
                tail_ok, tail_err, _, tail_timeout = _probe_records(
                    ["bcftools", "view", "-H", "--", str(path), tail_region],
                    contig_col=0,
                    pos_col=1,
                    expected_contig=contig,
                    require_record=False,
                    strip_comments=True,
                    timeout_sec=timeout_sec,
                )
                if tail_timeout:
                    return IndexVerificationResult(
                        valid=None,
                        index_path=index_path,
                        contigs_sampled=contigs_sampled,
                        timestamp_refreshed=False,
                        inconclusive=True,
                        reason=tail_err,
                    )
                if not tail_ok:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=contigs_sampled,
                        timestamp_refreshed=False,
                        reason=tail_err
                        or f"Variant tail random-access probe failed on {tail_region}.",
                    )
            contigs_sampled += 1

        refreshed, changed, refresh_note = _refresh_index_mtime(
            path, main_fd, main_id, index_path, index_fd, index_id, touch=touch
        )
        if changed:
            return IndexVerificationResult(
                valid=None,
                index_path=index_path,
                contigs_sampled=contigs_sampled,
                timestamp_refreshed=False,
                inconclusive=True,
                reason=refresh_note,
            )
        return IndexVerificationResult(
            valid=True,
            index_path=index_path,
            contigs_sampled=contigs_sampled,
            timestamp_refreshed=refreshed,
            reason=refresh_note,
        )
