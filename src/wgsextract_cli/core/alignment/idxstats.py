"""Canonical ``samtools idxstats`` invocation and output parser."""

from __future__ import annotations

from collections.abc import Callable
from os import fspath
from typing import Any, NamedTuple

from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.utils import run_command

# CRAM idxstats decodes every container; more than 4 threads only slows it.
MAX_IDXSTATS_THREADS = 4


class IdxStatsRow(NamedTuple):
    """One tab-separated row from ``samtools idxstats``."""

    name: str
    length: int
    mapped: int
    unmapped: int

    @property
    def total(self) -> int:
        return self.mapped + self.unmapped


def parse_idxstats_text(stdout: str, *, strict: bool = False) -> list[IdxStatsRow]:
    """Parse ``samtools idxstats`` tab-separated stdout into rows.

    With ``strict=False`` (default), lines with fewer than 4 tab-separated
    columns are ignored. With ``strict=True``, only 4-column lines are parsed
    and non-integer counts raise ``ValueError``.
    """
    rows: list[IdxStatsRow] = []
    for line in stdout.splitlines():
        parts = line.split("\t")
        if strict:
            if len(parts) != 4:
                continue
        elif len(parts) < 4:
            continue
        rows.append(
            IdxStatsRow(
                parts[0],
                int(parts[1]),
                int(parts[2]),
                int(parts[3]),
            )
        )
    return rows


def idxstats_command(
    path: PathInput,
    *,
    threads: str | int | None = None,
    cap_threads: bool = True,
) -> list[str]:
    """Build the ``samtools idxstats`` command line.

    Omits ``-@`` when ``threads`` is None so BAM index lookups keep the
    3-argument form ``["samtools", "idxstats", path]``.
    """
    cmd = ["samtools", "idxstats"]
    if threads is not None:
        count = max(1, int(threads))
        if cap_threads:
            count = min(count, MAX_IDXSTATS_THREADS)
        cmd.extend(["-@", str(count)])
    cmd.append(fspath(path))
    return cmd


def run_idxstats(
    path: PathInput,
    *,
    threads: str | int | None = None,
    cap_threads: bool = True,
    runner: Callable[..., Any] | None = None,
) -> list[IdxStatsRow]:
    """Run ``samtools idxstats`` and return parsed rows (raises on failure)."""
    invoke = run_command if runner is None else runner
    res = invoke(
        idxstats_command(path, threads=threads, cap_threads=cap_threads),
        capture_output=True,
    )
    return parse_idxstats_text(str(res.stdout))


def try_idxstats(
    path: PathInput,
    *,
    threads: str | int | None = None,
    cap_threads: bool = True,
    runner: Callable[..., Any] | None = None,
) -> list[IdxStatsRow] | None:
    """Run ``samtools idxstats`` with ``check=False``, returning None on error."""
    invoke = run_command if runner is None else runner
    try:
        res = invoke(
            idxstats_command(path, threads=threads, cap_threads=cap_threads),
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return parse_idxstats_text(str(res.stdout))
