"""Small synthetic BAM and Realign params helpers decoupled from test_realign.py."""

from __future__ import annotations

import hashlib
import random
from pathlib import Path
from typing import Any

from tests.htslib_helpers import sam_to_bam
from wgsextract_cli.api._specs.reads import ReadsRealignParams

FRAG = 300
_OLD_ALIGNMENT_CACHE: dict[tuple[bytes, int], tuple[bytes, bytes]] = {}


def _args(source: Any, **overrides: Any) -> ReadsRealignParams:
    values: dict[str, Any] = {
        "input": source,
        "threads": 2,
        "memory": "100M",
        "no_preflight": True,
        "platform": "illumina",
    }
    values.update(overrides)
    return ReadsRealignParams(**values)


def _old_alignment(tmp_path: Path, genome: str, pairs: int = 150) -> tuple[str, int]:
    """A coordinate-sorted, indexed BAM of FR pairs on the genome under its old
    contig name ``old1``, with pair p0 duplicated as ``dup``."""
    dest = tmp_path / "old" / "x.bam"
    key = (hashlib.sha256(genome.encode("ascii")).digest(), pairs)
    cached = _OLD_ALIGNMENT_CACHE.get(key)
    if cached is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        bam_bytes, bai_bytes = cached
        dest.write_bytes(bam_bytes)
        Path(f"{dest}.bai").write_bytes(bai_bytes)
        return str(dest), pairs + 1
    rng = random.Random(11)
    starts = rng.sample(range(len(genome) - FRAG), pairs)
    names = [f"p{i}" for i in range(pairs)] + ["dup"]
    starts.append(starts[0])
    qual = "I" * 100
    lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:old1\tLN:{len(genome)}",
        "@RG\tID:old\tSM:OldName",
    ]
    for name, start in zip(names, starts, strict=True):
        mate = start + FRAG - 100
        lines += [
            f"{name}\t99\told1\t{start + 1}\t60\t100M\t=\t{mate + 1}\t{FRAG}\t"
            f"{genome[start : start + 100]}\t{qual}\tRG:Z:old",
            f"{name}\t147\told1\t{mate + 1}\t60\t100M\t=\t{start + 1}\t{-FRAG}\t"
            f"{genome[mate : mate + 100]}\t{qual}\tRG:Z:old",
        ]
    built = sam_to_bam(lines, dest)
    _OLD_ALIGNMENT_CACHE[key] = (
        Path(built).read_bytes(),
        Path(f"{built}.bai").read_bytes(),
    )
    return built, pairs + 1
