"""Create and restore lossless, reference-free FASTQ archives, and merge or
split a sample's FASTQs by lane, run and mate."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError

from ._params import Params, param
from ._runtime import CancelToken, ProgressCallback, execute
from ._shared import input_param, outdir_param, threads_param

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True, kw_only=True)
class FastqArchiveParams(Params):
    """Archive a single-end FASTQ or a synchronized pair without changing the input."""

    COMMAND = "fastq archive"

    r1: Path = param(doc="First or only FASTQ; plain, gzip or BGZF.", path="file")
    r2: Path | None = param(None, doc="Matching read 2 FASTQ.", path="file")
    output: Path = param(doc="New .wgfq archive to write.", path="file", writes=True)

    def write_folders(self) -> Iterator[Path]:
        yield self.output.expanduser().parent


@dataclass(frozen=True, kw_only=True)
class FastqRestoreParams(Params):
    """Verify a FASTQ archive and restore the original, uncompressed FASTQ bytes."""

    COMMAND = "fastq restore"

    input: Path = input_param("The .wgfq archive to restore.")
    output: Path = param(
        doc="New plain FASTQ for read 1 (or single-end reads).",
        path="file",
        writes=True,
    )
    output_r2: Path | None = param(
        None,
        doc="New plain FASTQ for read 2; required for a paired archive.",
        path="file",
        writes=True,
    )

    def write_folders(self) -> Iterator[Path]:
        yield self.output.expanduser().parent
        if self.output_r2 is not None:
            yield self.output_r2.expanduser().parent


@dataclass(frozen=True, kw_only=True)
class FastqMergeParams(Params):
    """Merge a sample's FASTQs, found from any one of them: the files beside
    it whose names differ only in the read (``_R1``/``_1``), lane (``_L001``)
    and chunk (``_001``) tokens. Each file's run (flowcell) and lane come from
    its first read, else its name. A lane's chunks are always joined; R1 and
    R2 are joined in the same order, and their read counts must match. The
    output is recompressed as BGZF (``<sample>_R1.fastq.gz`` and ``_R2``,
    ``<sample>_interleaved.fastq.gz``, or ``<sample>.fastq.gz`` for
    single-end reads; a run or lane kept apart adds ``_<flowcell>`` or
    ``_L<lane>``). The inputs are never changed."""

    COMMAND = "fastq merge"

    input: Path = input_param("Any one of the sample's FASTQ files.")
    merge_lanes: bool = param(
        False,
        help="Join the lanes of a run into one file per mate.",
        action="store_true",
    )
    merge_runs: bool = param(
        False,
        help="Join different sequencing runs (flowcells) too; kept apart otherwise.",
        action="store_true",
    )
    interleave: bool = param(
        False,
        help="Write each pair's R1 and R2 reads alternately into one file.",
        action="store_true",
    )
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # Merge reads every sibling it finds, not just the one named: a
        # server checks each (found by name, before any is opened).
        from wgsextract_cli.core.fastq_reads import sibling_paths

        yield from super().implied_paths()
        for sibling in sibling_paths(self.input.expanduser()):
            yield "input", sibling

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (self.merge_lanes or self.merge_runs or self.interleave):
            raise UsageError(
                "Choose what to merge: --merge-lanes, --merge-runs or --interleave."
            )


@dataclass(frozen=True, kw_only=True)
class FastqSplitParams(Params):
    """Split one FASTQ by each read's own name: an interleaved file into R1
    and R2 (by the read's mate, else by alternation), and reads by lane or by
    sequencing run (flowcell). Splitting by run disentangles files a vendor
    merged from different runs, such as a WGS and an exome run, or even two
    samples. Writes BGZF FASTQs named ``<sample>[_<flowcell>][_L<lane>]
    [_R1|_R2].fastq.gz`` and reports each one's reads; the input is never
    changed. Nothing to split (one run, one lane, not interleaved) is an
    error."""

    COMMAND = "fastq split"

    input: Path = input_param("The FASTQ file to split.")
    split_pairs: bool = param(
        False,
        help="Split interleaved pairs into R1 and R2 files.",
        action="store_true",
    )
    split_lanes: bool = param(
        False, help="Write each lane's reads to their own files.", action="store_true"
    )
    split_runs: bool = param(
        False,
        help="Write each sequencing run's (flowcell's) reads to their own files.",
        action="store_true",
    )
    outdir: Path | None = outdir_param()
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (self.split_pairs or self.split_lanes or self.split_runs):
            raise UsageError(
                "Choose how to split: --split-pairs, --split-lanes or --split-runs."
            )


def merge(
    params: FastqMergeParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write the merged FASTQs (roles ``fastq_r1``, ``fastq_r2``,
    ``fastq_interleaved`` or ``fastq``, each with its ``reads``)."""
    from wgsextract_cli.commands.fastq_sets import run_merge

    return execute(params, run_merge, progress=progress, cancel=cancel, check=check)


def split(
    params: FastqSplitParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write each part (role ``fastq_part``, with its ``reads``, ``run``,
    ``lane`` and ``mate``)."""
    from wgsextract_cli.commands.fastq_sets import run_split

    return execute(params, run_split, progress=progress, cancel=cancel, check=check)


def archive(
    params: FastqArchiveParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Write a new archive (output role ``fastq_archive``)."""
    from wgsextract_cli.commands.fastq import run_archive

    return execute(params, run_archive, progress=progress, cancel=cancel, check=check)


def restore(
    params: FastqRestoreParams,
    *,
    progress: ProgressCallback | None = None,
    cancel: CancelToken | None = None,
    check: bool = True,
) -> CommandResult:
    """Restore verified reads (output roles ``fastq_r1`` and ``fastq_r2``)."""
    from wgsextract_cli.commands.fastq import run_restore

    return execute(params, run_restore, progress=progress, cancel=cancel, check=check)


__all__ = [
    "FastqArchiveParams",
    "FastqMergeParams",
    "FastqRestoreParams",
    "FastqSplitParams",
    "archive",
    "merge",
    "restore",
    "split",
]
