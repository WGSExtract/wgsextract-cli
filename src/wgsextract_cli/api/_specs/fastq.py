"""Parameter declarations for the fastq API and command runners."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .._params import Params
from .._shared import input_param

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True, kw_only=True)
class FastqInfoParams(Params):
    """Describe a sample's FASTQs, found from any one of them (as ``reads
    merge`` finds them): each file's compression, mate, lane, run (flowcell)
    and read count, exact for small files and estimated from a bounded sample
    otherwise, with the sampled read length, base quality, sequencer and
    platform. Reads only the start of each file and writes nothing."""

    COMMAND = "fastq info"

    input: Path = input_param("Any one of the sample's FASTQ files.")

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        # Like reads merge, it reads every sibling: a server checks each.
        from wgsextract_cli.core.fastq_reads import sibling_paths

        yield from super().implied_paths()
        for sibling in sibling_paths(self.input.expanduser()):
            yield "input", sibling
