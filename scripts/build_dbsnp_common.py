#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the dbSNP 157 common rsID VCFs for GRCh38, GRCh37 and T2T-CHM13.

NCBI last published a ``common_all`` VCF for build 151; build 157 comes only as
one 26-28 GB VCF per assembly. This derives the smaller files from it.

Usage (from the repository root, with bgzip, tabix and samtools on PATH):

    pixi run -e dev python scripts/build_dbsnp_common.py ids    --work DIR
    pixi run -e dev python scripts/build_dbsnp_common.py filter --work DIR --build hg38
    pixi run -e dev python scripts/build_dbsnp_common.py filter --work DIR --build hg19
    pixi run -e dev python scripts/build_dbsnp_common.py lift   --work DIR \
        --chain grch38-chm13v2.chain.gz --reference chm13v2.0.fa.gz

DIR/inputs holds the pinned NCBI files in INPUTS (with the two build 157 .tbi
indexes), already checked against
NCBI's digests.

A build 157 record on chromosomes 1-22, X, Y or MT is kept when dbSNP flags it
COMMON, or its rsID is, or replaces by merging, one in either build 151 common
file. INFO is cut to the variant class, genes and these flags:

- COMMON: dbSNP 157's own flag;
- B151: in a build 151 common file, under this rsID or a merged one;
- OLDRS: the build 151 common rsIDs since merged into this one.

The T2T file is the GRCh38 file lifted with the T2T consortium's chain, so it is
a conversion and not an NCBI release. A record is kept only when exactly one
chain block covers its whole REF, and CHM13 has the REF there, or for an SNV one
of its ALTs (REF and ALT are then exchanged and the record is flagged SWAP).
Insertions and deletions are then left-aligned on CHM13.
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import json
import mmap
import os
import re
import subprocess
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import NamedTuple

import numpy as np

INPUTS = {
    "hg38": "GCF_000001405.40.gz",
    "hg19": "GCF_000001405.25.gz",
    "old_hg38": "common151_hg38.vcf.gz",
    "old_hg19": "common151_hg19.vcf.gz",
    "merged": "refsnp-merged.json.bz2",
}
REFERENCES = {"hg38": "GRCh38.p14", "hg19": "GRCh37.p13", "t2t": "T2T-CHM13v2.0"}
CHROMS = (*(str(n) for n in range(1, 23)), "X", "Y", "MT")
BGZF_EOF = bytes.fromhex("1f8b08040000000000ff0600424302001b0003000000000000000000")
COMPLEMENT = bytes.maketrans(b"ACGTN", b"TGCAN")
BASES = frozenset((b"A", b"C", b"G", b"T"))
MERGED_ID_RE = re.compile(rb'"refsnp_id"\s*:\s*"?(\d+)')
MERGED_INTO_RE = re.compile(rb'"merged_into"\s*:\s*\[([^\]]*)\]')
AMBIGUOUS = -1

HEADER = """##fileformat=VCFv4.2
##source=dbSNP
##dbSNP_BUILD_ID=157
##reference={reference}
##wgsextractSubset=dbSNP 157 COMMON records plus build 151 common rsIDs{note}
##INFO=<ID=VC,Number=1,Type=String,Description="Variation class">
##INFO=<ID=GENEINFO,Number=1,Type=String,Description="Gene symbol:gene ID pairs, separated by |">
##INFO=<ID=COMMON,Number=0,Type=Flag,Description="Flagged common by dbSNP 157">
##INFO=<ID=B151,Number=0,Type=Flag,Description="In a dbSNP 151 common file, under this rsID or a merged one">
##INFO=<ID=OLDRS,Number=.,Type=String,Description="Build 151 common rsIDs since merged into this rsID">
"""
SWAP_HEADER = (
    '##INFO=<ID=SWAP,Number=0,Type=Flag,Description="CHM13 carries a GRCh38 ALT '
    'allele; REF and ALT were exchanged">\n'
)


def nc_accession(chrom: str, contigs: Iterable[str]) -> str:
    """The RefSeq accession of ``chrom`` among a VCF index's contig names."""
    number = {"X": 23, "Y": 24, "MT": 12920}.get(chrom) or int(chrom)
    prefix = f"NC_{number:06d}."
    found = [name for name in contigs if name.startswith(prefix)]
    if len(found) != 1:
        raise SystemExit(f"Expected one {prefix}* contig, found {found}")
    return found[0]


# --- rsIDs to keep -----------------------------------------------------------


def vcf_rsids(path: Path) -> np.ndarray:
    """Distinct numeric rsIDs in a VCF's ID column."""
    ids: list[np.ndarray] = []
    batch: list[int] = []
    with subprocess.Popen(
        ["bgzip", "-dc", "-@", "3", str(path)], stdout=subprocess.PIPE
    ) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            if line[:1] == b"#":
                continue
            for name in line.split(b"\t", 3)[2].split(b";"):
                if name[:2] == b"rs":
                    batch.append(int(name[2:]))
            if len(batch) >= 2_000_000:
                ids.append(np.array(batch, dtype=np.int64))
                batch.clear()
    if proc.returncode:
        raise SystemExit(f"bgzip failed on {path}")
    ids.append(np.array(batch, dtype=np.int64))
    return np.unique(np.concatenate(ids))


def read_merges(lines: Iterable[bytes]) -> tuple[np.ndarray, np.ndarray]:
    """Sorted merged rsIDs and their destination, or AMBIGUOUS if not one."""
    sources: list[int] = []
    targets: list[int] = []
    for line in lines:
        rsid, into = MERGED_ID_RE.search(line), MERGED_INTO_RE.search(line)
        if rsid is None or into is None:
            raise SystemExit(f"Unexpected merge record: {line[:200]!r}")
        found = set(re.findall(rb"\d+", into[1]))
        sources.append(int(rsid[1]))
        targets.append(int(found.pop()) if len(found) == 1 else AMBIGUOUS)
    source = np.array(sources, dtype=np.int64)
    order = np.argsort(source)
    return source[order], np.array(targets, dtype=np.int64)[order]


def resolve(ids: np.ndarray, source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """Follow merges to the current rsID; AMBIGUOUS where there isn't one."""
    current = ids.copy()
    if not len(source):
        return current
    for _ in range(64):
        at = np.minimum(np.searchsorted(source, current), len(source) - 1)
        moved = source[at] == current
        if not moved.any():
            return current
        current[moved] = target[at[moved]]
    at = np.minimum(np.searchsorted(source, current), len(source) - 1)
    current[source[at] == current] = AMBIGUOUS  # a cycle
    return current


def write_bitmap(ids: np.ndarray, path: Path) -> None:
    bits = np.zeros(int(ids.max()) // 8 + 1, dtype=np.uint8)
    np.bitwise_or.at(bits, ids >> 3, (1 << (ids & 7)).astype(np.uint8))
    bits.tofile(path)


def run_ids(work: Path) -> None:
    inputs = work / "inputs"
    with ProcessPoolExecutor(2) as pool:
        old = np.unique(
            np.concatenate(
                list(
                    pool.map(
                        vcf_rsids,
                        [inputs / INPUTS[f"old_{b}"] for b in ("hg38", "hg19")],
                    )
                )
            )
        )
    with bz2.open(inputs / INPUTS["merged"], "rb") as lines:
        source, target = read_merges(lines)
    save_ids(work, old, source, target)


def save_ids(
    work: Path, old: np.ndarray, source: np.ndarray, target: np.ndarray
) -> None:
    current = resolve(old, source, target)
    usable = current != AMBIGUOUS
    moved = usable & (current != old)
    write_bitmap(np.unique(current[usable]), work / "keep.bitmap")
    np.save(work / "old_ids.npy", old)
    np.save(work / "old_current.npy", current)
    summary = {
        "old_ids": len(old),
        "merged_since": int(moved.sum()),
        "ambiguous_merge": int((~usable).sum()),
    }
    (work / "ids.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(json.dumps(summary))


# --- filter ------------------------------------------------------------------


def filter_lines(
    lines: Iterable[bytes],
    chrom: bytes,
    keep: bytes | mmap.mmap,
    aliases: dict[int, list[int]],
    stats: Counter[str],
) -> Iterator[bytes]:
    limit = len(keep)
    total = 0
    for line in lines:
        total += 1
        _, pos, name, ref, alt, _, _, info = line.split(b"\t", 7)
        rsid = int(name[2:])
        byte = rsid >> 3
        old = byte < limit and keep[byte] >> (rsid & 7) & 1
        if not old and b"COMMON" not in info:
            continue
        tokens = info.rstrip().split(b";")
        common = b"COMMON" in tokens
        if not (old or common):
            continue
        out = [
            field
            for field in tokens
            if field == b"COMMON" or field.startswith((b"VC=", b"GENEINFO="))
        ]
        if old:
            out.append(b"B151")
            if rsid in aliases:
                names = ",".join(f"rs{n}" for n in aliases[rsid])
                out.append(b"OLDRS=" + names.encode())
        stats["common" if common else "only_151"] += 1
        stats["common_and_151"] += bool(common and old)
        yield (
            b"\t".join((chrom, pos, name, ref, alt, b".", b".", b";".join(out) or b"."))
            + b"\n"
        )
    stats["read"] += total


def load_aliases(work: Path) -> dict[int, list[int]]:
    old = np.load(work / "old_ids.npy")
    current = np.load(work / "old_current.npy")
    moved = (current != old) & (current != AMBIGUOUS)
    result: dict[int, list[int]] = {}
    for new, previous in zip(current[moved].tolist(), old[moved].tolist(), strict=True):
        result.setdefault(new, []).append(previous)
    return result


def write_bgzf(path: Path, lines: Iterable[bytes]) -> None:
    with path.open("wb") as out:
        with subprocess.Popen(
            ["bgzip", "-c", "-l", "9"], stdin=subprocess.PIPE, stdout=out
        ) as proc:
            assert proc.stdin is not None
            proc.stdin.writelines(lines)
            proc.stdin.close()
    if proc.returncode:
        raise SystemExit(f"bgzip failed writing {path}")


def filter_chrom(work: Path, build: str, chrom: str) -> dict[str, int]:
    vcf = work / "inputs" / INPUTS[build]
    contigs = subprocess.check_output(["tabix", "-l", str(vcf)], text=True).split()
    region = nc_accession(chrom, contigs)
    stats: Counter[str] = Counter()
    with (
        (work / "keep.bitmap").open("rb") as handle,
        mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as keep,
        subprocess.Popen(
            ["tabix", str(vcf), region], stdout=subprocess.PIPE, bufsize=1 << 20
        ) as proc,
    ):
        assert proc.stdout is not None
        write_bgzf(
            work / f"{build}.{chrom}.part",
            filter_lines(proc.stdout, chrom.encode(), keep, load_aliases(work), stats),
        )
    if proc.returncode or not stats["read"]:
        raise SystemExit(f"tabix failed on {vcf} {region}")
    return dict(stats)


def join_parts(work: Path, build: str, note: str = "", extra: str = "") -> Path:
    """Header and per-chromosome BGZF parts as one indexed VCF."""
    target = work / f"dbsnp157_common_{build}.vcf.gz"
    header = HEADER.format(reference=REFERENCES[build], note=note) + extra
    header += "".join(f"##contig=<ID={chrom}>\n" for chrom in CHROMS)
    header += "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    head = work / f"{build}.header.part"
    write_bgzf(head, [header.encode()])
    parts = [head, *(work / f"{build}.{chrom}.part" for chrom in CHROMS)]
    with target.open("wb") as out:
        for part in parts:
            data = part.read_bytes()
            if not data.endswith(BGZF_EOF):
                raise SystemExit(f"{part} is truncated")
            out.write(data[: -len(BGZF_EOF)])
        out.write(BGZF_EOF)
    for part in parts:
        part.unlink()
    subprocess.check_call(["tabix", "-f", "-p", "vcf", str(target)])
    return target


def finish(
    work: Path, build: str, stats: dict[str, dict[str, int]], target: Path
) -> None:
    total: Counter[str] = Counter()
    for row in stats.values():
        total.update(row)
    summary = {
        "file": target.name,
        "bytes": target.stat().st_size,
        "total": dict(total),
        "chromosomes": stats,
    }
    (work / f"{build}.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(json.dumps({**summary, "chromosomes": len(stats)}))


def run_filter(work: Path, build: str, jobs: int) -> None:
    with ProcessPoolExecutor(jobs) as pool:
        futures = {c: pool.submit(filter_chrom, work, build, c) for c in CHROMS}
        stats = {chrom: future.result() for chrom, future in futures.items()}
    finish(work, build, stats, join_parts(work, build))


# --- lift to T2T-CHM13 -------------------------------------------------------


class Block(NamedTuple):
    start: int  # 0-based, on GRCh38
    end: int
    chrom: str  # CHM13 chromosome
    target: int  # 0-based on the target strand
    size: int  # target chromosome length
    reverse: bool


class Lifted(NamedTuple):
    chrom: str
    pos: int
    ref: bytes
    alt: bytes
    swapped: bool


def plain(name: str) -> str:
    name = name.removeprefix("chr")
    return "MT" if name == "M" else name


def read_chain(lines: Iterable[str]) -> dict[str, list[Block]]:
    blocks: dict[str, list[Block]] = {}
    for line in lines:
        fields = line.split()
        if not fields:
            continue
        if fields[0] == "chain":
            source, chrom = plain(fields[2]), plain(fields[7])
            if fields[4] != "+":
                raise SystemExit("A chain's source strand must be +")
            size, reverse = int(fields[8]), fields[9] == "-"
            at, to = int(fields[5]), int(fields[10])
            continue
        length = int(fields[0])
        if chrom in CHROMS:
            blocks.setdefault(source, []).append(
                Block(at, at + length, chrom, to, size, reverse)
            )
        if len(fields) == 3:
            at += length + int(fields[1])
            to += length + int(fields[2])
    for rows in blocks.values():
        rows.sort()
    return blocks


def reverse_complement(sequence: bytes) -> bytes:
    return sequence.translate(COMPLEMENT)[::-1]


def left_align(sequence: bytes, at: int, alleles: list[bytes]) -> int:
    """Trim alleles and move them to their leftmost place, as VCF requires.

    Reversing an indel in a repeat leaves it at the right-hand end of the repeat.
    """
    while all(len(allele) > 1 for allele in alleles) or at > 0:
        if len({allele[-1:] for allele in alleles}) > 1:
            break
        if any(len(allele) == 1 for allele in alleles):
            at -= 1
            alleles[:] = [sequence[at : at + 1] + allele for allele in alleles]
        alleles[:] = [allele[:-1] for allele in alleles]
    while (
        all(len(allele) > 1 for allele in alleles)
        and len({allele[:1] for allele in alleles}) == 1
    ):
        at += 1
        alleles[:] = [allele[1:] for allele in alleles]
    return at


class Lifter:
    def __init__(self, blocks: list[Block], sequences: dict[str, bytes]) -> None:
        self.blocks = blocks
        self.starts = [block.start for block in blocks]
        # The furthest end so far: finds overlapping blocks without a scan.
        self.reach: list[int] = []
        for block in blocks:
            self.reach.append(max(block.end, self.reach[-1] if self.reach else 0))
        self.sequences = sequences

    def block(self, start: int, end: int) -> Block | str:
        """The only block touching [start, end), if it covers all of it."""
        at = bisect_right(self.starts, end - 1) - 1
        found: list[Block] = []
        while at >= 0 and self.reach[at] > start:
            if self.blocks[at].end > start:
                found.append(self.blocks[at])
            at -= 1
        if not found:
            return "unmapped"
        if len(found) > 1:
            return "several_blocks"
        only = found[0]
        return only if only.start <= start and only.end >= end else "partly_mapped"

    def lift(self, pos: int, ref: bytes, alt: bytes) -> Lifted | str:
        start = pos - 1
        block = self.block(start, start + len(ref))
        if isinstance(block, str):
            return block
        sequence = self.sequences[block.chrom]
        alts = alt.split(b",")
        to = block.target + start - block.start
        if block.reverse:
            to = block.size - to - len(ref)
            if all(len(a) == len(ref) for a in alts):
                ref, alts = reverse_complement(ref), list(map(reverse_complement, alts))
            else:
                # The shared first base ends up last: anchor on the base before.
                if any(a[:1] != ref[:1] for a in alts) or to < 1:
                    return "unanchored_indel"
                if sequence[to : to + len(ref)] != reverse_complement(ref):
                    return "reference_mismatch"
                anchor = sequence[to - 1 : to]
                ref = anchor + reverse_complement(ref[1:])
                alts = [anchor + reverse_complement(a[1:]) for a in alts]
                to -= 1
        found = sequence[to : to + len(ref)]
        swapped = False
        if found != ref:
            if len(ref) != 1 or found not in alts or found not in BASES:
                return "reference_mismatch"
            alts = [ref if a == found else a for a in alts]
            ref, swapped = found, True
        if any(len(a) != len(ref) for a in alts):
            alleles = [ref, *alts]
            to = left_align(sequence, to, alleles)
            ref, *alts = alleles
        return Lifted(block.chrom, to + 1, ref, b",".join(alts), swapped)


def read_sequence(reference: Path, chrom: str) -> bytes:
    name = "chrM" if chrom == "MT" else f"chr{chrom}"
    text = subprocess.check_output(["samtools", "faidx", str(reference), name])
    return text.split(b"\n", 1)[1].replace(b"\n", b"").upper()


def lift_chrom(work: Path, chain: Path, reference: Path, chrom: str) -> dict[str, int]:
    opener = gzip.open if chain.suffix == ".gz" else open
    with opener(chain, "rt", encoding="ascii") as lines:
        blocks = read_chain(lines).get(chrom, [])
    targets = {block.chrom for block in blocks}
    lifter = Lifter(blocks, {name: read_sequence(reference, name) for name in targets})
    stats: Counter[str] = Counter()
    vcf = work / "dbsnp157_common_hg38.vcf.gz"
    rows: dict[str, list[tuple[int, bytes]]] = {}
    with subprocess.Popen(["tabix", str(vcf), chrom], stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            stats["read"] += 1
            _, pos, name, ref, alt, _, _, info = line.rstrip().split(b"\t")
            placed = lifter.lift(int(pos), ref, alt)
            if isinstance(placed, str):
                stats[placed] += 1
                continue
            stats["lifted"] += 1
            stats["swapped"] += placed.swapped
            stats["other_chromosome"] += placed.chrom != chrom
            if placed.swapped:
                info += b";SWAP"
            rows.setdefault(placed.chrom, []).append(
                (
                    placed.pos,
                    b"\t".join((name, placed.ref, placed.alt, b".", b".", info)),
                )
            )
    if proc.returncode or not stats["read"]:
        raise SystemExit(f"tabix failed on {vcf} {chrom}")
    for target, found in rows.items():
        with (work / f"t2t.{chrom}.{target}.rows").open("wb") as out:
            out.writelines(b"%d\t%s\n" % row for row in found)
    return dict(stats)


def sort_chrom(work: Path, chrom: str) -> None:
    rows: list[tuple[int, bytes]] = []
    for source in CHROMS:
        path = work / f"t2t.{source}.{chrom}.rows"
        if path.exists():
            with path.open("rb") as lines:
                for line in lines:
                    pos, rest = line.split(b"\t", 1)
                    rows.append((int(pos), rest))
            path.unlink()
    rows.sort()
    name = chrom.encode()
    write_bgzf(
        work / f"t2t.{chrom}.part", (b"%s\t%d\t%s" % (name, *row) for row in rows)
    )


def run_lift(work: Path, chain: Path, reference: Path, jobs: int) -> None:
    for stale in work.glob("t2t.*.rows"):
        stale.unlink()
    with ProcessPoolExecutor(jobs) as pool:
        futures = {
            c: pool.submit(lift_chrom, work, chain, reference, c) for c in CHROMS
        }
        stats = {chrom: future.result() for chrom, future in futures.items()}
        list(pool.map(sort_chrom, [work] * len(CHROMS), CHROMS))
    note = "; lifted from GRCh38 with grch38-chm13v2.chain, not an NCBI release"
    finish(work, "t2t", stats, join_parts(work, "t2t", note, SWAP_HEADER))


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("step", choices=("ids", "filter", "lift"))
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--build", choices=("hg38", "hg19"))
    parser.add_argument("--chain", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    args = parser.parse_args()
    if args.step == "ids":
        run_ids(args.work)
    elif args.step == "filter":
        if not args.build:
            parser.error("filter needs --build")
        run_filter(args.work, args.build, args.jobs)
    else:
        if not (args.chain and args.reference):
            parser.error("lift needs --chain and --reference")
        run_lift(args.work, args.chain, args.reference, args.jobs)


if __name__ == "__main__":
    main()
