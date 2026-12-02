"""Consume labelled VCF lines and their final summary."""

import contextlib
import subprocess
from collections.abc import Iterable
from typing import IO

from ._confidence_reporting import ConfidenceSummary
from .paths import PathInput
from .process_output import start_with_stderr_tail
from .utils import WGSExtractError


class OutputError(WGSExtractError):
    """bgzip, not the reading bcftools, failed."""


def bgzip_labels(
    labelled: Iterable[str | ConfidenceSummary], sink: IO[bytes], out_vcf: PathInput
) -> ConfidenceSummary:
    writer, writer_errors = start_with_stderr_tail(
        ["bgzip", "-c"], stdin=subprocess.PIPE, stdout=sink
    )
    assert writer.stdin is not None
    stopped = False
    try:
        summary = collect_labels(labelled, writer.stdin)
    except OSError:
        stopped = True  # bgzip stopped reading: its status and stderr say why
    finally:
        with contextlib.suppress(OSError):
            writer.stdin.close()
        status = writer.wait()
        writer_errors.join()
        if status != 0 or stopped:
            raise OutputError(f"bgzip failed writing {out_vcf}: {writer_errors.tail()}")
    return summary


def collect_labels(
    labelled: Iterable[str | ConfidenceSummary], sink: IO[str] | None = None
) -> ConfidenceSummary:
    for item in labelled:
        if isinstance(item, ConfidenceSummary):
            return item
        if sink is not None:
            sink.write(item + "\n")
    raise WGSExtractError("Labelling produced no summary.")
