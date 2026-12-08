"""Parameter declarations for the fastq API and command runners."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.utils import UsageError

from .._params import Params, param
from .._shared import input_param, outdir_param, threads_param

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True, kw_only=True)
class FastqInfoParams(Params):
    """Describe a sample's FASTQs, found from any one of them (as ``fastq
    merge`` finds them): each file's compression, mate, lane, run (flowcell)
    and read count, exact for small files and estimated from a bounded sample
    otherwise, with the sampled read length, base quality, sequencer and
    platform. Reads only the start of each file and writes nothing."""

    COMMAND = "fastq info"

    input: Path = input_param("Any one of the sample's FASTQ files.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # Like merge, it reads every sibling: a server checks each.
        from wgsextract_cli.core.fastq_reads import sibling_paths

        yield from super().implied_paths()
        for sibling in sibling_paths(self.input.expanduser()):
            yield "input", sibling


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
