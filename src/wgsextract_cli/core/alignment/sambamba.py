"""Replay file-based alignment commands after sambamba crashes."""

import signal
from os import fspath
from pathlib import Path

from wgsextract_cli.core import stop
from wgsextract_cli.core.alignment.samtools_commands import (
    get_sam_index_cmd,
    get_sam_view_cmd,
)
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import ToolExecutionError, run_command

_CRASH_SIGNALS = (
    signal.SIGSEGV,
    getattr(signal, "SIGBUS", None),
    signal.SIGABRT,
    signal.SIGILL,
    signal.SIGFPE,
    getattr(signal, "SIGKILL", None),
)


def sambamba_crash_signal(returncode: int) -> str | None:
    """Name a retryable signal, never a requested stop or an ordinary exit."""
    checkpoint()
    if stop.requested() or -returncode not in _CRASH_SIGNALS:
        return None
    return signal.Signals(-returncode).name


def _run_with_fallback(
    command: list[str],
    fallback: list[str],
    *,
    remove_before_retry: PathInput | None = None,
) -> str:
    try:
        run_command(command)
    except ToolExecutionError as error:
        if command[0] != "sambamba" or not (
            crash_signal := sambamba_crash_signal(error.returncode)
        ):
            raise
        subcommand = command[1]
        warn(
            "sambamba_fallback",
            f"sambamba {subcommand} crashed ({crash_signal}); "
            f"retrying once with samtools {subcommand}.",
            subcommand=subcommand,
            signal=crash_signal,
        )
        if remove_before_retry is not None:
            Path(remove_before_retry).unlink(missing_ok=True)
        run_command(fallback)
        return fallback[0]
    return command[0]


def run_sam_index(
    file: PathInput,
    threads: str = "1",
    *,
    index: PathInput | None = None,
    prefer_sambamba: bool = True,
) -> str:
    """Write an index and return the name of the tool that produced it."""
    return _run_with_fallback(
        get_sam_index_cmd(file, threads, index=index, prefer_sambamba=prefer_sambamba),
        get_sam_index_cmd(file, threads, index=index, prefer_sambamba=False),
        # Newer samtools can mistake a partial positional index for another input.
        remove_before_retry=index,
    )


def run_sam_view(
    file: PathInput,
    output: PathInput,
    *,
    fmt: str = "BAM",
    reference: PathInput | None = None,
    is_input_sam: bool = False,
) -> None:
    args = [fspath(file), "-o", fspath(output)]
    _run_with_fallback(
        get_sam_view_cmd(fmt=fmt, reference=reference, is_input_sam=is_input_sam)
        + args,
        get_sam_view_cmd(
            fmt=fmt,
            reference=reference,
            is_input_sam=is_input_sam,
            prefer_sambamba=False,
        )
        + args,
    )
