"""Verify decoded BAM/CRAM records with multi-threaded samtools checksum, ordered
16-bit flag digests, and a capability-gated exact Python decoder fallback."""

from __future__ import annotations

__lazy_modules__ = ["numpy", "numpy.typing"]

import functools
import gzip
import hashlib
import os
import subprocess
import zlib
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from struct import Struct
from typing import IO, Protocol, TypeVar

import numpy as np
import numpy.typing as npt

from wgsextract_cli.core.alignment.publication import alignment_format
from wgsextract_cli.core.conversion_evidence import (
    FileIdentity,
    build_identity,
    checked_stat,
    fd_change_time,
    fingerprint_windows,
    stat_values,
    update_windowed_fingerprint,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.execution_context import context_thread
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.process_registry import launch_program, managed_process
from wgsextract_cli.core.result_files import FINGERPRINT_PREFIX
from wgsextract_cli.core.run_log import record_command

_T = TypeVar("_T")

_U16 = Struct("<H")
_U32 = Struct("<I")
_FLAG_COUNTS = Struct("<HHI")
_WIDTH = {
    b"A": 1,
    b"c": 1,
    b"C": 1,
    b"s": 2,
    b"S": 2,
    b"i": 4,
    b"I": 4,
    b"f": 4,
    b"d": 8,
}
_INTEGERS = {b"c", b"C", b"s", b"S", b"i", b"I"}
_SIGNED = {b"c", b"s", b"i"}

_STREAM_CHUNK = 4 << 20
_BGZF_HEADER = 18
_BGZF_EOF_PAYLOAD = b"\x03\x00"
# CRAM required_fields=0x002 emits a minimal BAM record (32B fixed + "*\0" qname = 34B).
_FIXED_RECORD_PAYLOAD = 34
_FIXED_RECORD_BYTES = 4 + _FIXED_RECORD_PAYLOAD
_FLAG_FLUSH_BYTES = 256 << 10
_CHECKPOINT_INTERVAL = 64
_FALLBACK_CHECKPOINT_INTERVAL = 4096

_CHECKSUM_SUPPORT_CACHE: dict[str, bool] = {}


class _ByteStream(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def samtools_checksum_supported(tool: str | None = None) -> bool:
    """Whether the active samtools binary supports ``samtools checksum -OO`` (1.22+)."""
    resolved = tool or get_tool_path("samtools") or "samtools"
    cached = _CHECKSUM_SUPPORT_CACHE.get(resolved)
    if cached is not None:
        return cached
    try:
        proc = launch_program(
            subprocess.run,
            [resolved, "checksum", "-h"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=15,
        )
        combined = (proc.stdout or "") + (proc.stderr or "")
        supported = "Usage: samtools checksum" in combined and "-O" in combined
    except (OSError, subprocess.SubprocessError):
        supported = False
    _CHECKSUM_SUPPORT_CACHE[resolved] = supported
    return supported


def _checksum_command(
    target: str,
    ref: Path | None,
    *,
    stored_tags: bool,
    threads: int,
) -> list[str]:
    """Order-sensitive native checksum (``-OO`` hashes absolute file ordinal across
    read groups) covering sequence, qualities, coordinates, CIGAR, mate fields,
    and all auxiliary tags. Full 16-bit flags are verified separately because
    samtools checksum truncates flags to uint8."""
    args = [
        "samtools",
        "checksum",
        "-PCMc",
        "-OO",
        "-b",
        "0xfff",
        "-f",
        "0",
        "-F",
        "0",
        "-t",
        "*",
        "-T",
        "-v",
    ]
    if threads > 1:
        args += ["-@", str(threads - 1)]
    if ref is not None:
        args += ["--reference", str(ref)]
        if stored_tags:
            args += ["--input-fmt-option", "decode_md=0"]
    if target == "-":
        args.append("-")
    else:
        args += ["--", target]
    return args


def _decode_view_command(
    target: str,
    ref: Path | None,
    *,
    stored_tags: bool,
    threads: int,
) -> list[str]:
    args = ["samtools", "view", "-u"]
    if threads > 1:
        args += ["-@", str(threads - 1)]
    if ref is not None:
        args += ["-T", str(ref)]
        if stored_tags:
            args += ["--input-fmt-option", "decode_md=0"]
    if target == "-":
        args.append("-")
    else:
        args += ["--", target]
    return args


def _parse_checksum_output(raw: bytes) -> tuple[bytes, int]:
    text = raw.decode("utf-8")
    rows = [
        line.split("\t")
        for line in text.splitlines()
        if line and not line.startswith("#")
    ]
    all_row = next(
        (row for row in rows if len(row) >= 11 and row[0] == "all" and row[1] == "all"),
        None,
    )
    if all_row is None:
        raise ValueError("Incomplete samtools checksum output.")
    record_count = int(all_row[2])
    payload = "\n".join("\t".join(row) for row in rows).encode("utf-8")
    return hashlib.sha256(payload).digest(), record_count


def _drain(stream: IO[bytes], bucket: list[bytes]) -> None:
    bucket.append(stream.read())


def _read(stream: _ByteStream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("Incomplete BAM stream.")
    return data


def _u32(stream: _ByteStream) -> int:
    return int(_U32.unpack(_read(stream, 4))[0])


def _skip_header(stream: _ByteStream) -> None:
    if _read(stream, 4) != b"BAM\x01":
        raise ValueError("Expected decoded BAM from samtools.")
    _read(stream, _u32(stream))
    for _ in range(_u32(stream)):
        _read(stream, _u32(stream) + 4)


def _tags(block: bytes, pos: int) -> list[bytes]:
    tags = []
    while pos < len(block):
        start = pos
        kind = block[pos + 2 : pos + 3]
        value = pos + 3
        if kind in _WIDTH:
            pos = value + _WIDTH[kind]
        elif kind in {b"Z", b"H"}:
            pos = block.index(b"\x00", value) + 1
        elif kind == b"B":
            width = _WIDTH.get(block[value : value + 1])
            if width is None:
                raise ValueError("Invalid BAM array tag.")
            count = _U32.unpack_from(block, value + 1)[0]
            pos = value + 5 + width * count
        else:
            raise ValueError("Unknown BAM auxiliary tag type.")
        if pos > len(block):
            raise EOFError("Incomplete BAM auxiliary tag.")
        if kind in _INTEGERS:
            number = int.from_bytes(block[value:pos], "little", signed=kind in _SIGNED)
            tags.append(
                block[start : start + 2]
                + b"i"
                + number.to_bytes(8, "little", signed=True)
            )
        else:
            tags.append(block[start:pos])
    return sorted(tags)


def _digest_bam_stream(stream: _ByteStream) -> tuple[bytes, Counter[int]]:
    """Exact canonical BAM record SHA-256 and 16-bit flag counts (samtools < 1.22 fallback)."""
    _skip_header(stream)
    digest = hashlib.sha256()
    counts: Counter[int] = Counter()
    records = 0
    while size := stream.read(4):
        if len(size) != 4:
            raise EOFError("Incomplete BAM stream.")
        block = _read(stream, _U32.unpack(size)[0])
        cigar_count, flags, sequence_len = _FLAG_COUNTS.unpack_from(block, 12)
        variable = (
            32 + block[8] + 4 * cigar_count + (sequence_len + 1) // 2 + sequence_len
        )
        if variable > len(block):
            raise EOFError("Incomplete BAM record.")
        # BAM's bin is a derived coordinate lookup hint, not alignment data.
        fixed = block[:10] + block[12:variable]
        canonical = b"".join([_U32.pack(len(fixed)), fixed, *_tags(block, variable)])
        digest.update(_U32.pack(len(canonical)))
        digest.update(canonical)
        counts[flags] += 1
        records += 1
        if (records & (_FALLBACK_CHECKPOINT_INTERVAL - 1)) == 0:
            checkpoint()
    return digest.digest(), counts


def _stream_file_to_samtools(
    path: Path,
    args: list[str],
    consume_stdout: Callable[[IO[bytes]], _T],
) -> tuple[_T, FileIdentity]:
    """Read ``path`` once, hashing full SHA-256 + ``wgse-fp1`` while streaming to
    samtools stdin. Aborts immediately on broken pipe and fails closed."""
    before = checked_stat(path)
    size = before["size"]
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    full_sha = hashlib.sha256()
    fp = hashlib.sha256(b"wgse-fp1\0" + str(size).encode() + b"\0")
    windows = fingerprint_windows(size)

    record_command(args)
    tool = get_tool_path("samtools") or "samtools"

    out_bucket: list[_T] = []
    out_error: list[BaseException] = []
    stderr_bucket: list[bytes] = []
    offset = 0
    change_before: int | None = None

    def _run_consumer(stream: IO[bytes]) -> None:
        try:
            out_bucket.append(consume_stdout(stream))
        except BaseException as exc:
            out_error.append(exc)
        finally:
            with suppress(OSError):
                stream.close()

    try:
        with os.fdopen(
            os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb"
        ) as source:
            opened = os.fstat(source.fileno())
            if stat_values(opened) != before:
                raise CodedError(
                    "conversion_changed",
                    f"File changed since conversion or verification: {path}",
                )
            change_before = fd_change_time(source.fileno())
            with managed_process(
                [tool, *args[1:]],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process:
                assert process.stdin is not None
                assert process.stdout is not None
                assert process.stderr is not None
                out_thread = context_thread(_run_consumer, args=(process.stdout,))
                err_thread = context_thread(
                    _drain, args=(process.stderr, stderr_bucket)
                )
                out_thread.start()
                err_thread.start()
                write_error: OSError | None = None
                try:
                    while chunk := source.read(_STREAM_CHUNK):
                        checkpoint()
                        full_sha.update(chunk)
                        update_windowed_fingerprint(fp, windows, offset, chunk)
                        offset += len(chunk)
                        try:
                            process.stdin.write(chunk)
                        except OSError as exc:
                            write_error = exc
                            break
                finally:
                    try:
                        process.stdin.close()
                    except OSError as exc:
                        if write_error is None:
                            write_error = exc
                    out_thread.join()
                    err_thread.join()
                returncode = process.wait()
                stderr_data = stderr_bucket[0] if stderr_bucket else b""
                stdout_output = (
                    out_bucket[0]
                    if out_bucket and isinstance(out_bucket[0], bytes)
                    else b""
                )
                if returncode:
                    raise subprocess.CalledProcessError(
                        returncode,
                        args,
                        output=stdout_output,
                        stderr=stderr_data,
                    )
                if write_error is not None:
                    detail = stderr_data.decode("utf-8", errors="replace").strip()
                    message = (
                        f"Alignment stream closed early while running "
                        f"{args[0]} {args[1]}."
                    )
                    if detail:
                        message = f"{message} {detail}"
                    raise ValueError(message) from write_error
                if out_error:
                    raise out_error[0]
            after = os.fstat(source.fileno())
            change_after = fd_change_time(source.fileno())
            if (
                offset != size
                or stat_values(after) != before
                or after.st_ctime_ns != opened.st_ctime_ns
                or change_after != change_before
            ):
                raise CodedError(
                    "conversion_changed",
                    f"File changed since conversion or verification: {path}",
                )
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot read {path}: {exc}") from exc
    if checked_stat(path) != before:
        raise CodedError(
            "conversion_changed",
            f"File changed since conversion or verification: {path}",
        )
    if not out_bucket:
        raise ValueError("Alignment digest stream produced no result.")
    file_id = build_identity(
        path,
        before,
        sha256=full_sha.hexdigest(),
        fingerprint=FINGERPRINT_PREFIX + fp.hexdigest(),
        change_time=change_before,
    )
    return out_bucket[0], file_id


def stream_decoded_digest_and_sha256(
    path: Path,
    ref: Path | None,
    *,
    stored_tags: bool = False,
    threads: int = 1,
) -> tuple[bytes, Counter[int], FileIdentity]:
    """Read ``path`` once to compute its full SHA-256, ``wgse-fp1`` fingerprint,
    exact canonical decoded-record digest, and 16-bit flag counts (samtools < 1.22)."""
    args = _decode_view_command("-", ref, stored_tags=stored_tags, threads=threads)

    def _consume(stream: IO[bytes]) -> tuple[bytes, Counter[int]]:
        with gzip.GzipFile(fileobj=stream, mode="rb") as decoded:
            return _digest_bam_stream(decoded)

    (digest, counts), file_id = _stream_file_to_samtools(path, args, _consume)
    return digest, counts, file_id


def stream_checksum_and_sha256(
    path: Path,
    ref: Path | None,
    *,
    stored_tags: bool = False,
    threads: int = 1,
) -> tuple[bytes, int, FileIdentity]:
    """Read ``path`` once to compute its full SHA-256, ``wgse-fp1`` fingerprint,
    and native multi-threaded ``samtools checksum -OO`` digest (falling back to
    the exact Python decoder when ``samtools checksum`` is unavailable)."""
    if not samtools_checksum_supported():
        digest, counts, file_id = stream_decoded_digest_and_sha256(
            path, ref, stored_tags=stored_tags, threads=threads
        )
        return digest, sum(counts.values()), file_id
    args = _checksum_command("-", ref, stored_tags=stored_tags, threads=threads)
    raw, file_id = _stream_file_to_samtools(path, args, lambda stream: stream.read())
    digest, count = _parse_checksum_output(raw)
    return digest, count, file_id


def _read_exact(stream: IO[bytes], size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        data = stream.read(remaining)
        if not data:
            if not chunks:
                return b""
            raise EOFError("Incomplete BAM stream.")
        chunks.append(data)
        remaining -= len(data)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _unpack_bgzf_block(header: bytes, body: bytes) -> bytes:
    block_len = len(header) + len(body)
    if block_len == 28 and body[:2] == _BGZF_EOF_PAYLOAD:
        return b""
    # samtools view -u emits level-0 stored deflate blocks (18B header + 5B stored hdr + data + 8B trailer).
    if len(body) > 13 and body[0] == 0x01:
        data_len = _U16.unpack_from(body, 1)[0]
        if 5 + data_len + 8 == len(body):
            return body[5 : 5 + data_len]
    return zlib.decompress(header + body, 16 + zlib.MAX_WBITS)


def _try_skip_bam_header(buf: bytearray) -> int | None:
    if len(buf) < 8:
        return None
    if buf[:4] != b"BAM\x01":
        raise ValueError("Expected decoded BAM from samtools.")
    l_text = int(_U32.unpack_from(buf, 4)[0])
    off = 8 + l_text
    if len(buf) < off + 4:
        return None
    n_ref = int(_U32.unpack_from(buf, off)[0])
    off += 4
    for _ in range(n_ref):
        if off + 4 > len(buf):
            return None
        l_name = int(_U32.unpack_from(buf, off)[0])
        if off + 8 + l_name > len(buf):
            return None
        off += 8 + l_name
    return off


@functools.cache
def _fixed_flag_dtype() -> np.dtype[np.void]:
    return np.dtype(
        [("bsize", "<u4"), ("pad", "V14"), ("flag", "<u2"), ("rest", "V18")]
    )


def _consume_flags(
    buf: bytearray,
    flag_hist: npt.NDArray[np.int64],
    flag_hash: hashlib._Hash,
) -> int:
    total = len(buf)
    if total >= _FIXED_RECORD_BYTES:
        n_full = (total // _FIXED_RECORD_BYTES) * _FIXED_RECORD_BYTES
        arr = np.frombuffer(
            buf, dtype=_fixed_flag_dtype(), count=n_full // _FIXED_RECORD_BYTES
        )
        if bool(np.all(arr["bsize"] == _FIXED_RECORD_PAYLOAD)):
            flags = arr["flag"]
            counts = np.bincount(flags)
            flag_hist[: len(counts)] += counts
            flag_hash.update(np.ascontiguousarray(flags, dtype="<u2").tobytes())
            return n_full
    pos = 0
    chunk_flags = bytearray()
    unpack_u32 = _U32.unpack_from
    with memoryview(buf) as view:
        while pos + 4 <= total:
            bsize = unpack_u32(buf, pos)[0]
            end = pos + 4 + bsize
            if end > total:
                break
            if bsize < 16:
                raise EOFError("Incomplete BAM record.")
            chunk_flags.extend(view[pos + 18 : pos + 20])
            pos = end
    if chunk_flags:
        flag_hash.update(chunk_flags)
        counts = np.bincount(np.frombuffer(chunk_flags, dtype="<u2"))
        flag_hist[: len(counts)] += counts
    return pos


def alignment_flags(
    path: Path,
    ref: Path | None = None,
    *,
    threads: int = 1,
) -> tuple[bytes, Counter[int]]:
    """Return ``(ordered_flag_sha256, flag_counts)`` for all 16-bit SAM FLAG values.

    For CRAM inputs, ``required_fields=0x002`` decodes only the FLAG data series
    into fixed 38-byte BAM records that NumPy tallies and hashes at tens of
    millions of records per second.
    """
    args = ["samtools", "view", "-u"]
    if threads > 1:
        args += ["-@", str(threads - 1)]
    if alignment_format(path) == "cram":
        args += ["--input-fmt-option", "required_fields=2"]
    if ref is not None:
        args += ["-T", str(ref)]
    args += ["--", str(path)]
    record_command(args)
    tool = get_tool_path("samtools") or "samtools"

    flag_hist = np.zeros(65536, dtype=np.int64)
    flag_hash = hashlib.sha256()
    buf = bytearray()
    header_skipped = False
    blocks = 0

    with managed_process([tool, *args[1:]], stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        stream = process.stdout
        while True:
            hdr = _read_exact(stream, _BGZF_HEADER)
            if not hdr:
                break
            bsize = _U16.unpack_from(hdr, 16)[0] + 1
            if bsize < _BGZF_HEADER:
                raise ValueError("Invalid BGZF block size.")
            body = _read_exact(stream, bsize - _BGZF_HEADER)
            if not body:
                raise EOFError("Incomplete BGZF block.")
            payload = _unpack_bgzf_block(hdr, body)
            blocks += 1
            if (blocks & (_CHECKPOINT_INTERVAL - 1)) == 0:
                checkpoint()
            if not payload:
                continue
            buf.extend(payload)
            if not header_skipped:
                off = _try_skip_bam_header(buf)
                if off is None:
                    continue
                del buf[:off]
                header_skipped = True
            if len(buf) >= _FLAG_FLUSH_BYTES:
                consumed = _consume_flags(buf, flag_hist, flag_hash)
                if consumed:
                    del buf[:consumed]
        if not header_skipped:
            raise EOFError("Incomplete BAM stream.")
        if buf:
            consumed = _consume_flags(buf, flag_hist, flag_hash)
            if consumed:
                del buf[:consumed]
        if buf:
            raise EOFError("Incomplete BAM record.")
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, args)

    counts: Counter[int] = Counter(
        {int(flag): int(flag_hist[flag]) for flag in np.flatnonzero(flag_hist)}
    )
    return flag_hash.digest(), counts


def count_alignment_flags(
    path: Path,
    ref: Path | None = None,
    *,
    threads: int = 1,
) -> Counter[int]:
    """Count exact 16-bit SAM FLAG values via multi-threaded ``samtools view -u``."""
    return alignment_flags(path, ref, threads=threads)[1]


def decoded_bam_digest(
    path: Path,
    ref: Path | None,
    *,
    stored_tags: bool = False,
    threads: int = 1,
) -> tuple[bytes, Counter[int]]:
    """Return ``(digest, flag_counts)`` using native multi-threaded samtools
    (including ordered 16-bit flags) or the exact Python decoder fallback."""
    tool = get_tool_path("samtools") or "samtools"
    if not samtools_checksum_supported(tool):
        args = _decode_view_command(
            str(path), ref, stored_tags=stored_tags, threads=threads
        )
        record_command(args)
        with managed_process(
            [tool, *args[1:]], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as process:
            assert process.stdout is not None
            assert process.stderr is not None
            stderr_bucket: list[bytes] = []
            err_thread = context_thread(_drain, args=(process.stderr, stderr_bucket))
            err_thread.start()
            try:
                with gzip.GzipFile(fileobj=process.stdout, mode="rb") as stream:
                    evidence = _digest_bam_stream(stream)
            except BaseException:
                with suppress(OSError):
                    process.stdout.close()
                err_thread.join()
                returncode = process.wait()
                if returncode:
                    raise subprocess.CalledProcessError(
                        returncode,
                        args,
                        stderr=stderr_bucket[0] if stderr_bucket else b"",
                    ) from None
                raise
            err_thread.join()
            if process.wait():
                raise subprocess.CalledProcessError(
                    process.returncode,
                    args,
                    stderr=stderr_bucket[0] if stderr_bucket else b"",
                )
        return evidence

    args = _checksum_command(str(path), ref, stored_tags=stored_tags, threads=threads)
    record_command(args)
    with managed_process(
        [tool, *args[1:]], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_data, stderr_data = process.communicate()
        if process.returncode:
            raise subprocess.CalledProcessError(
                process.returncode, args, output=stdout_data, stderr=stderr_data
            )
    checksum_digest, expected_records = _parse_checksum_output(stdout_data)
    flag_digest, counts = alignment_flags(path, ref, threads=threads)
    if sum(counts.values()) != expected_records:
        raise ValueError("Alignment record count mismatch between checksum and flags.")
    combined = hashlib.sha256(
        b"wgse-bam-digest-v2\0" + checksum_digest + flag_digest
    ).digest()
    return combined, counts
