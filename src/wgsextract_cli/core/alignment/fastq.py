"""FASTQ prefix validation, stream staging, and primary read verification."""

import gzip
import math
import os
import selectors
import sys
import tempfile
import zlib
from collections import deque
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core.alignment.read_counts import FastqStatistics
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError

DEFAULT_VALIDATION_RECORDS = 4096
DEFAULT_VALIDATION_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024


class _DefaultLimit:
    pass


_DEFAULT_LIMIT = _DefaultLimit()


def discarded_read_count(other: Path | None) -> int:
    """Count READ_OTHER records from a completed samtools FASTQ extraction."""
    if other is None or not other.exists():
        return 0
    with gzip.open(other, "rb") as reads:
        return sum(1 for _ in reads) // 4


def warn_discarded_reads(count: int) -> None:
    if count:
        warn(
            "paired_fastq_discarded_reads",
            f"{count:,} primary reads flagged neither first nor second of a pair "
            "(single-end) were left out of the paired FASTQ.",
            reads=count,
        )


def stage_read_input(path: str, directory: str, cleanup: ExitStack) -> str:
    """Spool a one-shot read stream so validation cannot consume mapper input."""
    from wgsextract_cli.core.operation_signals import checkpoint, report

    if Path(path).is_file():
        return path
    checkpoint()
    work = cleanup.enter_context(
        tempfile.TemporaryDirectory(prefix=".wgse_reads_", dir=directory)
    )
    suffix = "".join(Path(path).suffixes) or ".fq"
    staged = Path(work, f"reads{suffix}")
    try:
        report("reads_staging", f"Staging read stream {path}.")
        checkpoint()
        if sys.platform == "win32":
            with open(path, "rb", buffering=0) as source, staged.open("wb") as target:
                while True:
                    checkpoint()
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    target.write(chunk)
        else:
            flags = os.O_RDONLY | os.O_NONBLOCK
            source = os.fdopen(os.open(path, flags), "rb", buffering=0)
            selector: selectors.BaseSelector = selectors.DefaultSelector()
            try:
                try:
                    selector.register(source, selectors.EVENT_READ)
                except PermissionError:
                    # Linux epoll rejects regular files (e.g. redirected /dev/stdin).
                    selector.close()
                    selector = selectors.PollSelector()
                    selector.register(source, selectors.EVENT_READ)
                with source, staged.open("wb") as target, selector:
                    eof = False
                    saw_activity = False
                    while not eof:
                        checkpoint()
                        if selector.select(0.1):
                            saw_activity = True
                        elif not saw_activity:
                            continue
                        # Drain non-blocking reads until EAGAIN (None) or EOF (b"").
                        # On macOS, kqueue/poll can miss a FIFO writer's close after
                        # an earlier read wakeup; once activity has been observed,
                        # polling non-blocking read() after a select() timeout still
                        # yields None (EAGAIN) while open and b"" (EOF) once closed.
                        while True:
                            checkpoint()
                            chunk = source.read(1024 * 1024)
                            if chunk is None:
                                break
                            if not chunk:
                                eof = True
                                break
                            target.write(chunk)
            except BaseException:
                selector.close()
                source.close()
                raise
        with staged.open("rb") as sniff:
            compressed = sniff.read(2) == b"\x1f\x8b"
        if compressed and not staged.name.endswith(".gz"):
            renamed = staged.with_name(staged.name + ".gz")
            staged.rename(renamed)
            staged = renamed
    except OSError as error:
        raise WGSExtractError(f"Cannot stage read input {path}: {error}") from error
    return str(staged)


def fastq_input(path: str) -> bool:
    """FASTA and FASTQ are distinguished by content, not filename suffix."""
    if not Path(path).is_file():
        raise WGSExtractError(f"Read input must be a regular file: {path}")
    try:
        with open(path, "rb") as raw:
            compressed = raw.read(2) == b"\x1f\x8b"
            raw.seek(0)
            with (
                gzip.GzipFile(fileobj=raw) if compressed else nullcontext(raw) as stream
            ):
                return stream.read(1) != b">"
    except (OSError, EOFError, zlib.error) as error:
        raise WGSExtractError(f"Cannot read complete FASTQ {path}: {error}") from error


class _DecodedBudgetReached(Exception):
    """Raised when _FastqReader reaches its decoded byte cap before EOF."""


class _FastqReader:
    """Chunked plain/gzip/BGZF FASTQ reader with exact byte accounting."""

    def __init__(self, path: str, *, max_decoded_bytes: int | None = None) -> None:
        self.path = path
        if not Path(path).is_file():
            raise WGSExtractError(f"FASTQ input must be a regular file: {path}")
        try:
            self._raw: BinaryIO = open(path, "rb")
            self.file_size = os.fstat(self._raw.fileno()).st_size
            head = self._raw.read(2)
            self._compressed = head == b"\x1f\x8b"
            self._raw.seek(0)
        except OSError as error:
            raise WGSExtractError(
                f"Cannot read complete FASTQ {path}: {error}"
            ) from error
        self._max_decoded_bytes = max_decoded_bytes
        self._inflater = zlib.decompressobj(31) if self._compressed else None
        self._pending = b""
        self._raw_eof = False
        self._eof = False
        self._budget_exhausted = False
        self._lines: deque[bytes] = deque()
        self._partial: list[bytes] = []
        self.raw_consumed = 0
        self.decoded_total = 0
        self.decoded_used = 0

    def __enter__(self) -> "_FastqReader":
        return self

    def __exit__(self, *_exc: object) -> None:
        self._raw.close()

    def _remaining_budget(self) -> int:
        if self._max_decoded_bytes is None:
            return _CHUNK_BYTES
        return max(0, self._max_decoded_bytes - self.decoded_total)

    def _push_decoded(self, chunk: bytes) -> None:
        if not chunk:
            return
        if b"\n" not in chunk:
            self._partial.append(chunk)
            return
        first, rest = chunk.split(b"\n", 1)
        if self._partial:
            self._partial.append(first)
            self._partial.append(b"\n")
            self._lines.append(b"".join(self._partial))
            self._partial.clear()
        else:
            self._lines.append(first + b"\n")
        if rest:
            pieces = rest.split(b"\n")
            tail = pieces.pop()
            if pieces:
                self._lines.extend(line + b"\n" for line in pieces)
            if tail:
                self._partial.append(tail)

    def _advance_member(self) -> None:
        from wgsextract_cli.core.operation_signals import checkpoint

        while True:
            if self._pending:
                stripped = self._pending.lstrip(b"\x00")
                self.raw_consumed += len(self._pending) - len(stripped)
                if stripped:
                    self._pending = stripped
                    self._inflater = zlib.decompressobj(31)
                    return
                self._pending = b""
            if self._raw_eof:
                self._eof = True
                return
            checkpoint()
            self._pending = self._raw.read(_CHUNK_BYTES)
            if not self._pending:
                self._raw_eof = True
                self._eof = True
                return

    def _probe_gzip_eof(self) -> bool:
        """Return True iff the remaining gzip stream reaches valid EOF with
        zero further decoded bytes, without advancing past the decoded budget."""
        from wgsextract_cli.core.operation_signals import checkpoint

        if self._eof:
            return True
        assert self._inflater is not None
        raw_pos = self._raw.tell()
        inflater = self._inflater.copy()
        pending = self._pending
        raw_eof = self._raw_eof
        try:
            while True:
                if not pending and not raw_eof:
                    checkpoint()
                    pending = self._raw.read(_CHUNK_BYTES)
                    if not pending:
                        raw_eof = True
                        if not inflater.eof:
                            raise EOFError(
                                "Compressed file ended before the end-of-stream "
                                "marker was reached"
                            )
                        self._eof = True
                        return True
                chunk = inflater.decompress(pending, 1)
                if chunk:
                    self._raw.seek(raw_pos)
                    return False
                pending = inflater.unused_data or inflater.unconsumed_tail
                if inflater.eof:
                    while True:
                        if pending:
                            stripped = pending.lstrip(b"\x00")
                            if stripped:
                                pending = stripped
                                inflater = zlib.decompressobj(31)
                                break
                            pending = b""
                        if raw_eof:
                            self._eof = True
                            return True
                        checkpoint()
                        pending = self._raw.read(_CHUNK_BYTES)
                        if not pending:
                            raw_eof = True
                            self._eof = True
                            return True
        except (OSError, EOFError, zlib.error) as error:
            raise WGSExtractError(
                f"Cannot read complete FASTQ {self.path}: {error}"
            ) from error

    def _fill(self) -> None:
        from wgsextract_cli.core.operation_signals import checkpoint

        if self._eof:
            return
        try:
            if not self._compressed:
                while not self._lines and not self._eof:
                    remaining = self._remaining_budget()
                    if remaining == 0:
                        if self.raw_consumed >= self.file_size:
                            pos = self._raw.tell()
                            if not self._raw.read(1):
                                self._eof = True
                                break
                            self._raw.seek(pos)
                        self._budget_exhausted = True
                        raise _DecodedBudgetReached()
                    checkpoint()
                    chunk = self._raw.read(min(_CHUNK_BYTES, remaining))
                    if not chunk:
                        self._eof = True
                        break
                    self.raw_consumed += len(chunk)
                    self.decoded_total += len(chunk)
                    self._push_decoded(chunk)
                if self._eof and self._partial:
                    self._lines.append(b"".join(self._partial))
                    self._partial.clear()
                return

            assert self._inflater is not None
            while not self._lines and not self._eof:
                remaining = self._remaining_budget()
                if remaining == 0:
                    if self._probe_gzip_eof():
                        break
                    self._budget_exhausted = True
                    raise _DecodedBudgetReached()
                if not self._pending and not self._raw_eof:
                    checkpoint()
                    self._pending = self._raw.read(_CHUNK_BYTES)
                    if not self._pending:
                        self._raw_eof = True
                        if not self._inflater.eof:
                            raise EOFError(
                                "Compressed file ended before the end-of-stream "
                                "marker was reached"
                            )
                        self._eof = True
                        break
                chunk = self._inflater.decompress(
                    self._pending, min(_CHUNK_BYTES, remaining)
                )
                tail = self._inflater.unused_data or self._inflater.unconsumed_tail
                self.raw_consumed += len(self._pending) - len(tail)
                self._pending = tail
                self.decoded_total += len(chunk)
                if chunk:
                    self._push_decoded(chunk)
                if self._inflater.eof:
                    self._advance_member()
            if self._eof and self._partial:
                self._lines.append(b"".join(self._partial))
                self._partial.clear()
        except (OSError, EOFError, zlib.error) as error:
            raise WGSExtractError(
                f"Cannot read complete FASTQ {self.path}: {error}"
            ) from error

    def readline(self) -> bytes:
        if not self._lines and not self._eof:
            self._fill()
        if not self._lines:
            return b""
        line = self._lines.popleft()
        self.decoded_used += len(line)
        return line

    def has_more_data(self) -> bool:
        if self._lines or self._partial:
            return True
        if self._eof:
            return False
        if not self._compressed:
            try:
                pos = self._raw.tell()
                more = bool(self._raw.read(1))
                if more:
                    self._raw.seek(pos)
                else:
                    self._eof = True
                return more
            except OSError as error:
                raise WGSExtractError(
                    f"Cannot read complete FASTQ {self.path}: {error}"
                ) from error
        return not self._probe_gzip_eof()

    def next_record(self) -> tuple[bytes, int] | None:
        start_used = self.decoded_used
        try:
            try:
                header = self.readline()
            except _DecodedBudgetReached:
                if self._partial and not self._partial[0].startswith(b"@"):
                    raise WGSExtractError(
                        f"Invalid or truncated FASTQ: {self.path}"
                    ) from None
                raise
            if not header:
                return None
            name = header[1:].split()
            if not header.startswith(b"@") or not name:
                raise WGSExtractError(f"Invalid or truncated FASTQ: {self.path}")
            bases = 0
            line = b""
            while line := self.readline():
                if line.startswith(b"+"):
                    break
                bases += len(line.rstrip(b"\r\n"))
            if not line or not bases:
                raise WGSExtractError(f"Invalid or truncated FASTQ: {self.path}")
            qualities = 0
            while qualities < bases and (line := self.readline()):
                qualities += len(line.rstrip(b"\r\n"))
            if qualities != bases:
                raise WGSExtractError(f"Invalid or truncated FASTQ: {self.path}")
            token = name[0]
            if token.endswith((b"/1", b"/2")):
                token = token[:-2]
            return token, bases
        except _DecodedBudgetReached:
            self.decoded_used = start_used
            raise

    def estimate_reads(self, sampled: int) -> int:
        if sampled <= 0 or self.decoded_used <= 0 or self.decoded_total <= 0:
            return sampled
        if self._compressed:
            effective = self.raw_consumed * (self.decoded_used / self.decoded_total)
        else:
            effective = float(self.decoded_used)
        if effective <= 0:
            return sampled
        return max(sampled, math.ceil(self.file_size * sampled / effective))


def validate_fastq(
    r1: str,
    r2: str | None = None,
    *,
    max_records: int | None | _DefaultLimit = _DEFAULT_LIMIT,
    max_bytes: int | None | _DefaultLimit = _DEFAULT_LIMIT,
    exhaustive: bool = False,
) -> FastqStatistics:
    """Validate FASTQ structure and paired IDs over a bounded prefix (or to EOF
    when ``exhaustive=True``). Small files that reach EOF within the prefix
    return ``exact=True``; larger files extrapolate total reads and return
    ``exact=False`` so native aligners validate the full stream."""
    from wgsextract_cli.core.operation_signals import checkpoint, report

    resolved_records = (
        DEFAULT_VALIDATION_RECORDS
        if isinstance(max_records, _DefaultLimit)
        else max_records
    )
    resolved_bytes = (
        DEFAULT_VALIDATION_BYTES if isinstance(max_bytes, _DefaultLimit) else max_bytes
    )
    if not exhaustive:
        if resolved_records is not None and resolved_records <= 0:
            raise ValueError("max_records must be positive")
        if resolved_bytes is not None and resolved_bytes <= 0:
            raise ValueError("max_bytes must be positive")
    record_limit = None if exhaustive else resolved_records
    byte_limit = None if exhaustive else resolved_bytes

    reads = bases = 0
    if r2 is None:
        with _FastqReader(r1, max_decoded_bytes=byte_limit) as left:
            try:
                while (record := left.next_record()) is not None:
                    reads += 1
                    bases += record[1]
                    if reads % 1024 == 0:
                        report("reads_validation", f"Validated {reads:,} reads.")
                        checkpoint()
                    if (record_limit is not None and reads >= record_limit) or (
                        byte_limit is not None and left.decoded_used >= byte_limit
                    ):
                        if left.has_more_data():
                            return FastqStatistics(
                                left.estimate_reads(reads), bases / reads, exact=False
                            )
                        break
            except _DecodedBudgetReached:
                if reads > 0:
                    return FastqStatistics(
                        left.estimate_reads(reads), bases / reads, exact=False
                    )
                return FastqStatistics(1, None, exact=False)
        return FastqStatistics(reads, bases / reads if reads else None, exact=True)

    with (
        _FastqReader(r1, max_decoded_bytes=byte_limit) as left,
        _FastqReader(r2, max_decoded_bytes=byte_limit) as right,
    ):
        pairs = 0
        while True:
            left_budget = False
            right_budget = False
            left_rec: tuple[bytes, int] | None = None
            right_rec: tuple[bytes, int] | None = None
            try:
                left_rec = left.next_record()
            except _DecodedBudgetReached:
                left_budget = True
            if not left_budget:
                try:
                    right_rec = right.next_record()
                except _DecodedBudgetReached:
                    right_budget = True

            if left_budget:
                if not right.has_more_data():
                    raise WGSExtractError(
                        f"Paired FASTQ read count mismatch at pair {pairs + 1}: "
                        f"{r1}, {r2}"
                    )
                if pairs > 0:
                    estimated = left.estimate_reads(pairs) + right.estimate_reads(pairs)
                    return FastqStatistics(estimated, bases / reads, exact=False)
                return FastqStatistics(2, None, exact=False)

            if right_budget:
                if left_rec is None:
                    raise WGSExtractError(
                        f"Paired FASTQ read count mismatch at pair {pairs + 1}: "
                        f"{r1}, {r2}"
                    )
                if pairs > 0:
                    estimated = left.estimate_reads(pairs + 1) + right.estimate_reads(
                        pairs
                    )
                    return FastqStatistics(estimated, bases / reads, exact=False)
                return FastqStatistics(2, None, exact=False)

            if left_rec is None and right_rec is None:
                break
            pairs += 1
            if left_rec is None or right_rec is None:
                raise WGSExtractError(
                    f"Paired FASTQ read count mismatch at pair {pairs}: {r1}, {r2}"
                )
            if left_rec[0] != right_rec[0]:
                raise WGSExtractError(
                    f"Paired FASTQ read name mismatch at pair {pairs}: {r1}, {r2}"
                )
            reads += 2
            bases += left_rec[1] + right_rec[1]
            if reads % 1024 == 0:
                report("reads_validation", f"Validated {reads:,} reads.")
                checkpoint()
            if (record_limit is not None and pairs >= record_limit) or (
                byte_limit is not None
                and max(left.decoded_used, right.decoded_used) >= byte_limit
            ):
                left_more = left.has_more_data()
                right_more = right.has_more_data()
                if left_more != right_more:
                    raise WGSExtractError(
                        f"Paired FASTQ read count mismatch at pair {pairs + 1}: "
                        f"{r1}, {r2}"
                    )
                if left_more:
                    estimated = left.estimate_reads(pairs) + right.estimate_reads(pairs)
                    return FastqStatistics(estimated, bases / reads, exact=False)
                break
    return FastqStatistics(reads, bases / reads if reads else None, exact=True)


def check_primary_reads(
    path: str, expected: int, ref: str, *, threads: str | int = 1
) -> None:
    from wgsextract_cli.core.results import current_result
    from wgsextract_cli.core.utils import run_command

    result = run_command(
        [
            "samtools",
            "view",
            "-@",
            str(threads),
            "-c",
            "-F",
            "0x900",
            "-T",
            ref,
            path,
        ],
        capture_output=True,
    )
    observed = int(result.stdout.strip())
    if observed != expected:
        raise WGSExtractError(
            f"Alignment read count mismatch: {expected} input reads, "
            f"{observed} primary output records. Output was not published."
        )
    current_result().add_metrics(input_reads=expected, primary_records=observed)
