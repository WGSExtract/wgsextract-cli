"""Verify decoded BAM/CRAM records with multi-threaded samtools checksum and vectorized flag counts."""

from __future__ import annotations

import hashlib
import os
import subprocess
import zlib
from collections import Counter
from contextlib import suppress
from pathlib import Path
from struct import Struct
from typing import IO

import numpy as np
import numpy.typing as npt

from wgsextract_cli.core.alignment.publication import alignment_format
from wgsextract_cli.core.conversion_evidence import (
    FileIdentity,
    checked_stat,
    fingerprint_windows,
    stat_values,
    update_windowed_fingerprint,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.execution_context import context_thread
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.process_registry import managed_process
from wgsextract_cli.core.result_files import FINGERPRINT_PREFIX
from wgsextract_cli.core.run_log import record_command

_U16 = Struct("<H")
_U32 = Struct("<I")
_STREAM_CHUNK = 4 << 20
_BGZF_HEADER = 18
_BGZF_EOF_PAYLOAD = b"\x03\x00"
# CRAM required_fields=0x002 emits a minimal BAM record (32B fixed + "*\0" qname = 34B).
_FIXED_RECORD_PAYLOAD = 34
_FIXED_RECORD_BYTES = 4 + _FIXED_RECORD_PAYLOAD
_FIXED_FLAG_DTYPE = np.dtype(
    [("bsize", "<u4"), ("pad", "V14"), ("flag", "<u2"), ("rest", "V18")]
)
_FLAG_FLUSH_BYTES = 256 << 10
_CHECKPOINT_INTERVAL = 64


def _checksum_command(
    target: str,
    ref: Path | None,
    *,
    stored_tags: bool,
    threads: int,
) -> list[str]:
    """Order-sensitive native checksum covering all 12 SAM flags, sequence,
    qualities, coordinates, CIGAR, mate fields, and all auxiliary tags."""
    args = [
        "samtools",
        "checksum",
        "-PCMOc",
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


def stream_checksum_and_sha256(
    path: Path,
    ref: Path | None,
    *,
    stored_tags: bool = False,
    threads: int = 1,
) -> tuple[bytes, int, FileIdentity]:
    """Read ``path`` once to compute its full SHA-256, ``wgse-fp1`` fingerprint,
    and native multi-threaded ``samtools checksum`` digest."""
    before = checked_stat(path)
    size = before["size"]
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    full_sha = hashlib.sha256()
    fp = hashlib.sha256(b"wgse-fp1\0" + str(size).encode() + b"\0")
    windows = fingerprint_windows(size)

    args = _checksum_command("-", ref, stored_tags=stored_tags, threads=threads)
    record_command(args)
    tool = get_tool_path("samtools") or "samtools"

    stdout_bucket: list[bytes] = []
    stderr_bucket: list[bytes] = []
    offset = 0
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
            with managed_process(
                [tool, *args[1:]],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process:
                assert process.stdin is not None
                assert process.stdout is not None
                assert process.stderr is not None
                out_thread = context_thread(
                    _drain, args=(process.stdout, stdout_bucket)
                )
                err_thread = context_thread(
                    _drain, args=(process.stderr, stderr_bucket)
                )
                out_thread.start()
                err_thread.start()
                pipe_open = True
                try:
                    while chunk := source.read(_STREAM_CHUNK):
                        checkpoint()
                        full_sha.update(chunk)
                        update_windowed_fingerprint(fp, windows, offset, chunk)
                        offset += len(chunk)
                        if pipe_open:
                            try:
                                process.stdin.write(chunk)
                            except OSError:
                                pipe_open = False
                finally:
                    with suppress(OSError):
                        process.stdin.close()
                    out_thread.join()
                    err_thread.join()
                if process.wait():
                    raise subprocess.CalledProcessError(
                        process.returncode,
                        args,
                        output=stdout_bucket[0] if stdout_bucket else b"",
                        stderr=stderr_bucket[0] if stderr_bucket else b"",
                    )
            after = os.fstat(source.fileno())
            if (
                offset != size
                or stat_values(after) != before
                or after.st_ctime_ns != opened.st_ctime_ns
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
    digest, count = _parse_checksum_output(stdout_bucket[0] if stdout_bucket else b"")
    file_id: FileIdentity = {
        "path": str(path),
        "sha256": full_sha.hexdigest(),
        "fingerprint": FINGERPRINT_PREFIX + fp.hexdigest(),
        **before,
    }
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


def _consume_flags(
    buf: bytearray,
    flag_hist: npt.NDArray[np.int64],
    extra: Counter[int],
) -> int:
    total = len(buf)
    if total >= _FIXED_RECORD_BYTES:
        n_full = (total // _FIXED_RECORD_BYTES) * _FIXED_RECORD_BYTES
        arr = np.frombuffer(
            buf, dtype=_FIXED_FLAG_DTYPE, count=n_full // _FIXED_RECORD_BYTES
        )
        if bool(np.all(arr["bsize"] == _FIXED_RECORD_PAYLOAD)):
            counts = np.bincount(arr["flag"])
            flag_hist[: len(counts)] += counts
            return n_full
    pos = 0
    while pos + 4 <= total:
        bsize = _U32.unpack_from(buf, pos)[0]
        end = pos + 4 + bsize
        if end > total:
            break
        if bsize < 16:
            raise EOFError("Incomplete BAM record.")
        flag = _U16.unpack_from(buf, pos + 18)[0]
        extra[flag] += 1
        pos = end
    return pos


def count_alignment_flags(
    path: Path,
    ref: Path | None = None,
    *,
    threads: int = 1,
) -> Counter[int]:
    """Count exact 16-bit SAM FLAG values via multi-threaded ``samtools view -u``.

    For CRAM inputs, ``required_fields=0x002`` decodes only the FLAG data series
    into fixed 38-byte BAM records that NumPy tallies at tens of millions of
    records per second.
    """
    args = ["samtools", "view", "-u"]
    if threads > 1:
        args += ["-@", str(threads - 1)]
    if alignment_format(path) == "cram":
        args += ["--input-fmt-option", "required_fields=0x002"]
    if ref is not None:
        args += ["-T", str(ref)]
    args += ["--", str(path)]
    record_command(args)
    tool = get_tool_path("samtools") or "samtools"

    flag_hist = np.zeros(65536, dtype=np.int64)
    extra: Counter[int] = Counter()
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
                consumed = _consume_flags(buf, flag_hist, extra)
                if consumed:
                    del buf[:consumed]
        if not header_skipped:
            raise EOFError("Incomplete BAM stream.")
        if buf:
            consumed = _consume_flags(buf, flag_hist, extra)
            if consumed:
                del buf[:consumed]
        if buf:
            raise EOFError("Incomplete BAM record.")
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, args)

    counts: Counter[int] = Counter(
        {int(flag): int(flag_hist[flag]) for flag in np.flatnonzero(flag_hist)}
    )
    counts.update(extra)
    return counts


def decoded_bam_digest(
    path: Path,
    ref: Path | None,
    *,
    stored_tags: bool = False,
    threads: int = 1,
) -> tuple[bytes, Counter[int]]:
    """Return ``(checksum_digest, flag_counts)`` using native multi-threaded samtools."""
    args = _checksum_command(str(path), ref, stored_tags=stored_tags, threads=threads)
    record_command(args)
    tool = get_tool_path("samtools") or "samtools"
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
    digest, expected_records = _parse_checksum_output(stdout_data)
    counts = count_alignment_flags(path, ref, threads=threads)
    if sum(counts.values()) != expected_records:
        raise ValueError("Alignment record count mismatch between checksum and flags.")
    return digest, counts
