"""BGZF: the blocked gzip that htslib needs for random access."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import stat
import subprocess
import sys
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import IO, TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

from wgsextract_cli.core._bgzf_magic import _GZIP_MAGIC
from wgsextract_cli.core._bgzf_magic import is_bgzf_stream as is_bgzf_stream
from wgsextract_cli.core._compression_threads import configured_compression_threads
from wgsextract_cli.core.conversion_evidence import fd_change_time
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.download_progress import CancelEvent
from wgsextract_cli.core.execution_context import context_thread
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import (
    PathInput,
    dataless_read_refused,
    is_reparse_link,
    same_stat_file,
    stat_identity_time_ns,
)
from wgsextract_cli.core.utils import WGSExtractError, popen, wait_with_cancel

RegularFileIdentity = tuple[int, int, int, int, int, int | None]


class VerifiedInputChangedError(Exception):
    """Raised when a verified input file changes identity before or during BGZF processing."""


_BGZF_EOF_MARKER = bytes.fromhex(
    "1f8b08040000000000ff0600424302001b0003000000000000000000"
)


def bgzip_command(*args: str, threads: int | str | None = None) -> list[str]:
    """Build a compression command for a writer not already sharded."""
    count = configured_compression_threads(threads)
    return ["bgzip", *(["-@", count] if int(count) > 1 else []), *args]


def is_bgzf(path: str) -> bool:
    """
    Whether path starts with a BGZF block: a gzip header whose extra field has
    the BC subfield. Another gzip with an extra field (RAZF, which NIH serves
    hs37d5 as) is not one: htslib can't index it.
    """
    try:
        with open(path, "rb") as f:
            return is_bgzf_stream(f)
    except OSError as e:
        if dataless_read_refused(e):
            raise
        raise WGSExtractError(f"Failed to inspect gzip header for {path}: {e}") from e


def fd_regular_file_identity(fd: int) -> RegularFileIdentity | None:
    """Stable identity for an already-open regular file descriptor, or None."""
    try:
        info = os.fstat(fd)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    change_time: int | None = None
    if sys.platform == "win32":
        change_time = fd_change_time(fd)
        if change_time is None:
            return None
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        stat_identity_time_ns(info),
        change_time,
    )


def open_regular_nofollow(
    path: Path,
) -> tuple[BinaryIO, RegularFileIdentity] | None:
    """Open a regular non-symlink file and capture its stable identity."""
    try:
        lstat_info = os.lstat(path)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return None
    if (
        is_reparse_link(lstat_info)
        or not stat.S_ISREG(lstat_info.st_mode)
        or not lstat_info.st_ino
    ):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return None
    try:
        opened_info = os.fstat(fd)
        if not stat.S_ISREG(opened_info.st_mode) or not same_stat_file(
            lstat_info, opened_info
        ):
            os.close(fd)
            return None
        ident = fd_regular_file_identity(fd)
        if ident is None:
            os.close(fd)
            return None
        stream = os.fdopen(fd, "rb")
    except OSError as error:
        os.close(fd)
        if dataless_read_refused(error):
            raise
        return None
    return stream, ident


def regular_file_identity(path: Path) -> RegularFileIdentity | None:
    """Capture the stable identity of a regular non-symlink file at ``path``."""
    opened = open_regular_nofollow(path)
    if opened is None:
        return None
    stream, ident = opened
    stream.close()
    return ident


def _rewind_fd(stream: BinaryIO) -> None:
    """Rewind both a Python stream buffer and its underlying OS file descriptor."""
    stream.seek(0)
    os.lseek(stream.fileno(), 0, os.SEEK_SET)


def _ends_with_eof_block(stream: BinaryIO) -> bool:
    if stream.seek(0, io.SEEK_END) < len(_BGZF_EOF_MARKER):
        return False
    stream.seek(-len(_BGZF_EOF_MARKER), io.SEEK_END)
    return stream.read(len(_BGZF_EOF_MARKER)) == _BGZF_EOF_MARKER


def has_bgzf_eof(path: PathInput) -> bool:
    """Whether ``path`` ends with BGZF's end-of-file block, so wasn't cut short."""
    with open(path, "rb") as stream:
        return _ends_with_eof_block(stream)


def _check_bgzf_stream_intact(
    stream: BinaryIO, cancel_event: CancelEvent | None
) -> bool:
    try:
        stream.seek(0)
        if not is_bgzf_stream(stream):
            return False
        if not _ends_with_eof_block(stream):
            return False
        if cancel_event and cancel_event.is_set():
            return False
        _rewind_fd(stream)
        proc = popen(
            bgzip_command("-t"),
            stdin=stream,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, WGSExtractError) as error:
        if dataless_read_refused(error):
            raise
        return False
    return wait_with_cancel(proc, cancel_event)


def is_intact_bgzf(
    path: str,
    cancel_event: CancelEvent | None = None,
    *,
    opened: BinaryIO | None = None,
) -> bool:
    """Whether ``path`` is a complete, uncorrupted regular BGZF file with an EOF block."""
    if opened is not None:
        return _check_bgzf_stream_intact(opened, cancel_event)
    file_path = Path(path)
    with reference_read(file_path):
        result = open_regular_nofollow(file_path)
        if result is None:
            return False
        stream, ident = result
        with stream:
            if not _check_bgzf_stream_intact(stream, cancel_event):
                return False
            if fd_regular_file_identity(stream.fileno()) != ident:
                return False
        return regular_file_identity(file_path) == ident


class _GzipMembers(io.RawIOBase):
    """
    Every gzip member's content, ending at the first bytes that aren't one:
    RAZF appends its block index after the gzip data, where gzip.open fails.
    """

    def __init__(self, path: str, *, opened: BinaryIO | None = None) -> None:
        self._path = path
        self._owns_file = opened is None
        if opened is None:
            self._file: BinaryIO = open(path, "rb")
        else:
            opened.seek(0)
            self._file = opened
        self._inflater = zlib.decompressobj(zlib.MAX_WBITS | 16)
        self._pending = b""
        self._done = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer, /) -> int:
        while not self._pending and not self._done:
            self._pending = self._inflate()
        view = memoryview(buffer).cast("B")
        size = min(len(view), len(self._pending))
        view[:size] = self._pending[:size]
        self._pending = self._pending[size:]
        return size

    def _inflate(self) -> bytes:
        if self._inflater.eof:
            rest = self._inflater.unused_data
            rest += self._file.read(max(0, 2 - len(rest)))
            if rest[:2] != _GZIP_MAGIC:
                if rest:
                    logging.info(
                        f"{self._path}: ignoring data after the gzip stream "
                        "(an index, as RAZF appends)."
                    )
                self._done = True
                return b""
            self._inflater = zlib.decompressobj(zlib.MAX_WBITS | 16)
            return self._inflater.decompress(rest)
        chunk = self._file.read(1 << 20)
        if not chunk:
            raise EOFError(f"{self._path} ends before its gzip stream does.")
        return self._inflater.decompress(chunk)

    def close(self) -> None:
        if self._owns_file:
            self._file.close()
        super().close()


def open_decompressed(path: str, *, opened: BinaryIO | None = None) -> IO[bytes]:
    """A gzip file's content (every member), or a single-file zip's."""
    if opened is None:
        with open(path, "rb") as f:
            magic = f.read(2)
    else:
        opened.seek(0)
        magic = opened.read(2)
        opened.seek(0)
    if magic == b"PK":
        archive = zipfile.ZipFile(opened if opened is not None else path)
        members = [m for m in archive.infolist() if not m.is_dir()]
        if len(members) != 1:
            archive.close()
            raise WGSExtractError(
                f"{path} is a zip of {len(members)} files; expected one FASTA."
            )
        return archive.open(members[0])
    return io.BufferedReader(_GzipMembers(path, opened=opened), 1 << 20)


def _feed_decompressed(
    path: str,
    proc: subprocess.Popen[bytes],
    errors: list[BaseException],
    *,
    opened: BinaryIO | None = None,
) -> None:
    """Write path's decompressed content to proc's stdin (run in a thread)."""
    assert proc.stdin is not None
    try:
        guard = (
            reference_read(Path(path))
            if opened is not None
            else contextlib.nullcontext()
        )
        with guard, open_decompressed(path, opened=opened) as source:
            while chunk := source.read(1 << 20):
                proc.stdin.write(chunk)
    except BrokenPipeError:
        pass  # bgzip stopped: cancelled, or its exit status says why
    except (
        OSError,
        EOFError,
        RuntimeError,
        zlib.error,
        zipfile.BadZipFile,
        WGSExtractError,
    ) as e:
        errors.append(e)
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


def ensure_bgzf(
    path: str,
    status_callback: Callable[[str], None] | None = None,
    cancel_event: CancelEvent | None = None,
    *,
    threads: int | str | None = None,
    before_replace: Callable[[], None] | None = None,
    expected_identity: RegularFileIdentity | None = None,
    require_recompress: bool = False,
    on_published_identity: Callable[[RegularFileIdentity], None] | None = None,
) -> str | None:
    """
    Recompress path to BGZF in place (a non-.gz file becomes path + ".gz").

    Returns the BGZF path, or None if cancelled; raises WGSExtractError on failure
    or VerifiedInputChangedError if ``expected_identity`` or ``require_recompress``
    is violated.
    By default, compression uses the running command's thread budget.
    """
    file_path = Path(path)
    with contextlib.ExitStack() as stack:
        source_stream: BinaryIO | None = None
        if expected_identity is not None:
            stack.enter_context(reference_read(file_path))
            opened = open_regular_nofollow(file_path)
            if opened is None:
                raise VerifiedInputChangedError(f"Reference unavailable: {path}")
            source_stream, ident = opened
            stack.enter_context(source_stream)
            if ident != expected_identity:
                raise VerifiedInputChangedError(
                    f"Reference file identity changed: {path}"
                )
            try:
                already_bgzf = is_bgzf_stream(source_stream)
            except OSError as e:
                if dataless_read_refused(e):
                    raise
                raise WGSExtractError(
                    f"Failed to inspect gzip header for {path}: {e}"
                ) from e
        else:
            already_bgzf = is_bgzf(path)

        if already_bgzf:
            if require_recompress:
                raise VerifiedInputChangedError(
                    f"Expected non-BGZF input for recompression, but found BGZF: {path}"
                )
            if expected_identity is not None:
                assert source_stream is not None
                if (
                    fd_regular_file_identity(source_stream.fileno())
                    != expected_identity
                ):
                    raise VerifiedInputChangedError(
                        f"Reference file identity changed: {path}"
                    )
                source_stream.close()
                if regular_file_identity(file_path) != expected_identity:
                    raise VerifiedInputChangedError(
                        f"Reference file identity changed: {path}"
                    )
                if on_published_identity is not None:
                    on_published_identity(expected_identity)
            logging.info(f"{path} is already in BGZF format.")
            return path
        if cancel_event and cancel_event.is_set():
            return None

        logging.info(
            f"Recompressing {path} to BGZF format (required for fast access)..."
        )
        if status_callback:
            status_callback("Processing: Recompressing (BGZF)...")

        # By content, not name: some mirrors serve plain FASTA as .fa.gz, and YSEQ
        # serves hg19 as a single-file zip.
        if source_stream is not None:
            source_stream.seek(0)
            magic = source_stream.read(2)
            source_stream.seek(0)
        else:
            with open(path, "rb") as f:
                magic = f.read(2)
        compressed = magic in (b"\x1f\x8b", b"PK")
        new_path = path if path.endswith(".gz") else path + ".gz"
        tmp_path = path + ".tmp.gz"
        proc: subprocess.Popen[bytes] | None = None
        feed_errors: list[BaseException] = []
        command = bgzip_command("-c", threads=threads)
        try:
            with open(tmp_path, "wb") as f_out:
                if compressed:
                    # Decompress here, not with gzip(1): Windows has no native gzip.
                    proc = popen(command, stdin=subprocess.PIPE, stdout=f_out)
                    feeder = context_thread(
                        target=_feed_decompressed,
                        args=(path, proc, feed_errors),
                        kwargs={"opened": source_stream},
                        daemon=True,
                    )
                    feeder.start()
                elif source_stream is not None:
                    _rewind_fd(source_stream)
                    proc = popen(command, stdin=source_stream, stdout=f_out)
                else:
                    proc = popen([*command, path], stdout=f_out)
                wait_with_cancel(proc, cancel_event)
                if compressed:
                    feeder.join()
                if cancel_event and cancel_event.is_set():
                    return None
                if feed_errors:
                    first_error = feed_errors[0]
                    if isinstance(
                        first_error, OnlineOnlyError
                    ) or dataless_read_refused(first_error):
                        raise first_error
                    raise WGSExtractError(
                        f"Could not decompress {path}: {first_error}"
                    ) from first_error
                if proc.wait() != 0:
                    raise WGSExtractError(
                        f"BGZF recompression of {path} failed (bgzip exit {proc.wait()})."
                    )
            if expected_identity is not None:
                assert source_stream is not None
                if (
                    fd_regular_file_identity(source_stream.fileno())
                    != expected_identity
                ):
                    raise VerifiedInputChangedError(
                        f"Reference file identity changed during recompression: {path}"
                    )
                source_stream.close()
                if regular_file_identity(file_path) != expected_identity:
                    raise VerifiedInputChangedError(
                        f"Reference file identity changed before replace: {path}"
                    )
            from .sidecar_permissions import apply_source_read_mode

            apply_source_read_mode(tmp_path, path)
            if (
                expected_identity is not None
                and regular_file_identity(file_path) != expected_identity
            ):
                raise VerifiedInputChangedError(
                    f"Reference file identity changed before replace: {path}"
                )
            if before_replace is not None:
                before_replace()
            need_publish_identity = (
                expected_identity is not None or on_published_identity is not None
            )
            tmp_identity = (
                regular_file_identity(Path(tmp_path)) if need_publish_identity else None
            )
            Path(tmp_path).replace(new_path)
            if new_path != path:
                Path(path).unlink()
            if need_publish_identity:
                published_identity = regular_file_identity(Path(new_path))
                if (
                    tmp_identity is None
                    or published_identity is None
                    or published_identity[:4] != tmp_identity[:4]
                ):
                    raise VerifiedInputChangedError(
                        f"Recompressed reference changed after publish: {new_path}"
                    )
                if on_published_identity is not None:
                    on_published_identity(published_identity)
        except OSError as e:
            if dataless_read_refused(e):
                raise
            raise WGSExtractError(f"BGZF recompression of {path} failed: {e}") from e
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
            if Path(tmp_path).exists():
                Path(tmp_path).unlink()
        logging.info(f"Recompression to {new_path} complete.")
        return new_path
