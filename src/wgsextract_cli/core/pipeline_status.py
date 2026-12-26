"""Observe pipeline failures without assuming that stage order is exit order."""

import logging
import os
import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, NamedTuple

from wgsextract_cli.core import stop
from wgsextract_cli.core._windows_job import process_exit_time
from wgsextract_cli.core.download_progress import CancelEvent
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.process_registry import is_sigpipe, uses_windows_processes
from wgsextract_cli.core.windows_app_control import blocked_child

FAILURE_GRACE_SECONDS = 0.5

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
_UNKNOWN_STDIN = "Failed to read from standard input: unknown file type"
_PIPE_WRITES = (
    "[E::bgzf_close] File write failed",
    "Error: failed to write the record to standard output",
    "[mpileup] Error: close failed .. (null)",
)
_BWA_ALIGNERS = frozenset(
    {
        "bwa",
        "bwa-mem2",
        "bwa-mem3",
        "wgse-bwa",
        "wgse-bwa-mem2",
        "wgse-bwa-mem3",
        "wgse-bwa-mem3-compact",
    }
)
_BWA_FATAL_STDERR = (
    b"the 1st file has fewer sequences",
    b"the 2nd file has fewer sequences",
)
_MINIMAP2_ALIGNERS = frozenset({"minimap2", "wgse-minimap2"})
_MINIMAP2_FATAL_STDERR = (b"query files have different number of records",)
# htslib's warning, on a stream too, for BAM without the block that ends it.
_CUT_SHORT_STDERR = (b"EOF marker is absent",)
_CMD_PREFIXES = (b"[main] CMD:", b"[M::main] CMD:")


def _fatal_stderr_patterns(args: Sequence[str]) -> tuple[bytes, ...]:
    if not args:
        return ()
    tool = Path(args[0]).stem.casefold()
    if tool in _BWA_ALIGNERS:
        return _BWA_FATAL_STDERR
    if tool in _MINIMAP2_ALIGNERS:
        return _MINIMAP2_FATAL_STDERR
    return ()


def _find_fatal_stderr(stream: IO[bytes], patterns: Sequence[bytes]) -> str | None:
    if not patterns:
        return None
    stream.seek(0)
    for raw_line in stream:
        if raw_line.startswith(_CMD_PREFIXES):
            continue
        if any(pattern in raw_line for pattern in patterns):
            text = raw_line.decode(errors="replace").strip()
            return _ANSI_ESCAPE.sub("", text)
    return None


def _stderr_tail(stream: IO[bytes]) -> str:
    # The last 64 KiB: a kept report can hold a line per record.
    stream.seek(max(0, stream.seek(0, os.SEEK_END) - 65536))
    lines = stream.read().decode(errors="replace").strip().splitlines()
    return "\n".join(lines[-20:])


class _StageFailure(NamedTuple):
    secondary: bool
    name: str
    returncode: int
    detail: str


class PipelineError(WGSExtractError):
    def __init__(
        self, message: str, failed_stages: tuple[tuple[str, int], ...]
    ) -> None:
        super().__init__(message)
        self.failed_stages = failed_stages


@dataclass(frozen=True)
class PipelineStatus:
    codes: list[int | None]
    batches: list[int | None]
    exit_times: list[int | None]

    def exit_order(self, first: int, second: int) -> int:
        """Negative for earlier, positive for later, zero if undetermined."""
        before, after = self.batches[first], self.batches[second]
        if before is None or after is None:
            return 0
        if before != after:
            return before - after
        before, after = self.exit_times[first], self.exit_times[second]
        return before - after if before is not None and after is not None else 0


def wait_for_pipeline(
    procs: Sequence[subprocess.Popen[bytes]],
    cancel_event: CancelEvent | None,
    description: str,
    *,
    fail_fast: bool,
    require_full_stream: bool = False,
) -> PipelineStatus:
    """Wait for every stage, or with ``fail_fast`` until shortly after a failure.

    An upstream closed pipe is a failure only with ``require_full_stream``."""
    batches: list[int | None] = [None] * len(procs)
    batch = 0
    failure_deadline: float | None = None
    while True:
        stop.checkpoint()
        if cancel_event is not None and cancel_event.is_set():
            raise WGSExtractError(f"{description} cancelled")
        # Probe all stages even when the first stage is still writing.
        codes = [proc.poll() for proc in procs]
        if any(
            code not in (0, None) and batches[i] is None for i, code in enumerate(codes)
        ):
            # Confirm which producers are still alive after observing failures.
            # A process can exit between two polls in the initial sweep.
            codes = [
                proc.poll() if code is None else code
                for proc, code in zip(procs, codes, strict=True)
            ]
        for index, code in enumerate(codes):
            if code is not None and batches[index] is None:
                batches[index] = batch
        waiting = next(
            (proc for proc, code in zip(procs, codes, strict=True) if code is None),
            None,
        )
        if waiting is None:
            break
        timeout = 0.05
        if fail_fast and any(
            code not in (0, None)
            and (require_full_stream or index == len(procs) - 1 or not is_sigpipe(code))
            for index, code in enumerate(codes)
        ):
            # A producer can close stdout before its exit status is available.
            # Collect concurrent failures under one deadline: a live stage may
            # be blocked on input and must not hold up fail-fast cleanup.
            now = time.monotonic()
            if failure_deadline is None:
                failure_deadline = now + FAILURE_GRACE_SECONDS
            if now >= failure_deadline:
                break
            timeout = min(timeout, failure_deadline - now)
        try:
            waiting.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        batch += 1
    times = [
        process_exit_time(getattr(proc, "_handle", None))
        if uses_windows_processes() and code not in (None, 0)
        else None
        for proc, code in zip(procs, codes, strict=True)
    ]
    return PipelineStatus(codes, batches, times)


def _windows_mpileup_pipe_failure(
    status: PipelineStatus,
    index: int,
    commands: Sequence[Sequence[str]],
    tails: Sequence[str],
) -> bool:
    # Windows mpileup can exit 3 without a write diagnostic. The caller's
    # pre-input ploidy error is independent of mpileup's output, and it can
    # close stdin before the OS records that it has exited.
    following = index + 1
    return (
        uses_windows_processes()
        and status.codes[index] == 3
        and following < len(tails)
        and status.codes[following] not in (0, None)
        and len(commands[following]) >= 2
        and Path(commands[following][0]).stem.casefold() == "bcftools"
        and commands[following][1] == "call"
        and _mpileup_progress_only(tails[index])
        and tails[following].endswith("Could not initialize ploidy")
    )


def _mpileup_progress_only(tail: str) -> bool:
    return all(
        line.startswith(
            ("[mpileup] 1 samples in ", "[mpileup] maximum number of reads ")
        )
        for line in tail.splitlines()
    )


def check_pipeline(
    status: PipelineStatus,
    commands: Sequence[Sequence[str]],
    streams: Sequence[IO[bytes]],
    description: str,
    *,
    require_full_stream: bool = False,
) -> None:
    """Keep distinct failures, putting likely closed-pipe consequences last.

    With ``require_full_stream`` no stage may stop reading early, so a closed
    pipe is a failure even when every later stage succeeded. So is a BAM stream
    without its end marker, which samtools only warns about."""
    codes = status.codes
    tails = [
        _stderr_tail(stream) if code is not None else ""
        for stream, code in zip(streams, codes, strict=True)
    ]
    bcftools = [
        bool(args) and Path(args[0]).stem.casefold() == "bcftools" for args in commands
    ]
    stdin_errors = [
        is_bcf and tail == _UNKNOWN_STDIN
        for is_bcf, tail in zip(bcftools, tails, strict=True)
    ]
    failures: list[_StageFailure] = []
    for index, (args, code, tail) in enumerate(
        zip(commands, codes, tails, strict=True)
    ):
        if code is None:
            continue  # still running; the caller will reap it
        name = " ".join([Path(args[0]).name, *args[1:2]]) if args else "?"
        later = codes[index + 1 :]
        if code == 0:
            patterns = _fatal_stderr_patterns(args)
            if require_full_stream and index:
                patterns += _CUT_SHORT_STDERR
            if diagnostic := _find_fatal_stderr(streams[index], patterns):
                failures.append(
                    _StageFailure(
                        False,
                        name,
                        code,
                        f"{name} (exit {code}):\n{diagnostic}",
                    )
                )
            elif tail:
                logging.debug("%s stderr:\n%s", name, tail)
            continue
        if (
            is_sigpipe(code)
            and later
            and (
                (not require_full_stream and all(other == 0 for other in later))
                or any(
                    other not in (0, None) and not is_sigpipe(other) for other in later
                )
            )
        ) or (
            stdin_errors[index] and any(not failure.secondary for failure in failures)
        ):
            if tail:
                logging.debug("%s stderr:\n%s", name, tail)
            continue
        detail = f"{name} (exit {code})"
        if block := blocked_child(tail):
            detail += f": {block}"
        elif tail:
            detail += f":\n{tail}"
        mpileup = bcftools[index] and args[1:2] == ["mpileup"]
        # A producer may report a real error and close stdout long before it
        # exits. A later exit does not override an actionable diagnostic.
        has_no_error = not tail or (mpileup and _mpileup_progress_only(tail))
        exited_after_failure = has_no_error and any(
            codes[other] not in (None, 0) and status.exit_order(index, other) > 0
            for other in range(index + 1, len(codes))
        )
        secondary = exited_after_failure or (
            bool(later)
            and bcftools[index]
            and (
                any(message in tail for message in _PIPE_WRITES)
                or (
                    mpileup
                    and _windows_mpileup_pipe_failure(status, index, commands, tails)
                )
            )
        )
        failures.append(_StageFailure(secondary, name, code, detail))
    if failures:
        failures.sort(key=lambda failure: failure.secondary)
        details = "\n".join(failure.detail for failure in failures)
        raise PipelineError(
            f"{description} failed in {details}",
            tuple((failure.name, failure.returncode) for failure in failures),
        )
