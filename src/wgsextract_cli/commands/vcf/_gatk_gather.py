"""Stream GATK scatter shard VCFs, keeping only records owned by each shard."""

from __future__ import annotations

import bisect
import gzip
import json
import sys
from pathlib import Path
from typing import BinaryIO

Interval = tuple[str, int, int]


def stream_bounded_shards(
    entries: list[tuple[str, list[Interval]]], out: BinaryIO
) -> None:
    """Emit shard 0's header and each shard's owned records (POS inside intervals)."""
    expected_columns: bytes | None = None
    for index, (part, intervals) in enumerate(entries):
        by_contig: dict[bytes, list[tuple[int, int]]] = {}
        for contig, start, end in intervals:
            by_contig.setdefault(contig.encode("utf-8"), []).append((start, end))
        lookup: dict[bytes, tuple[list[int], list[int]]] = {}
        for contig_b, spans in by_contig.items():
            spans.sort()
            lookup[contig_b] = ([s for s, _ in spans], [e for _, e in spans])
        opener = gzip.open if part.lower().endswith((".gz", ".bgz")) else open
        columns: bytes | None = None
        with opener(part, "rb") as source:
            for line in source:
                if line.startswith(b"#"):
                    if line.startswith(b"#CHROM\t"):
                        columns = line.rstrip(b"\r\n")
                        if expected_columns is None:
                            expected_columns = columns
                        elif columns != expected_columns:
                            raise ValueError(
                                f"Shard VCF sample columns do not match shard 0: {part}"
                            )
                    if index == 0:
                        out.write(line)
                    continue
                if not line.strip():
                    continue
                chrom, pos_text, _ = line.split(b"\t", 2)
                spans_entry = lookup.get(chrom)
                if spans_entry is None:
                    continue
                starts, ends = spans_entry
                pos = int(pos_text)
                slot = bisect.bisect_right(starts, pos) - 1
                if slot >= 0 and pos <= ends[slot]:
                    out.write(line)
        if columns is None:
            raise ValueError(f"Shard VCF has no #CHROM header line: {part}")


if __name__ == "__main__":
    plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    stream_bounded_shards(
        [
            (
                str(item["part"]),
                [(str(c), int(s), int(e)) for c, s, e in item["intervals"]],
            )
            for item in plan
        ],
        sys.stdout.buffer,
    )
