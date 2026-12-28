"""Build validation and indexed reference bases for PGS scoring."""

import bisect
import gzip
import struct
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path

from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    canonical_build,
    display_build,
)
from wgsextract_cli.core.chromosomes import accession_builds, strip_chr_prefix
from wgsextract_cli.core.utils import UsageError, WGSExtractError


def check_build(lengths: dict[str, int], build: str, source: str) -> None:
    check_accessions(lengths, build, source)
    observed = build_from_chr1_length(lengths)
    if observed is not None and observed != canonical_build(build):
        raise UsageError(
            f"{source} contig lengths disagree with --build: "
            f"chromosome 1 indicates {display_build(observed)}, not {build}."
        )


def check_accessions(names: Iterable[str], build: str, source: str) -> None:
    """Refuse accessions of another build, which are read by chromosome alone."""
    if wrong := accession_builds(names) - {canonical_build(build)}:
        raise UsageError(
            f"{source} contig names disagree with --build: their accessions are "
            f"{display_build(min(wrong))}, not {build}."
        )


class Reference:
    """Random-access FASTA, including BGZF through its samtools .gzi index.

    Catalog scoring files need not be position-sorted. A chromosome cache
    would repeatedly decompress entire chromosomes on those files.
    """

    def __init__(self, path: Path, build: str | None = None) -> None:
        index = Path(str(path) + ".fai")
        if not index.is_file():
            raise UsageError("--ref needs an existing samtools .fai index.")
        names = []
        self.entries: dict[str, tuple[int, int, int, int]] = {}
        for line in index.read_text(encoding="utf-8").splitlines():
            fields = line.split("\t")
            names.append(fields[0])
            length, offset, bases, width = map(int, fields[1:5])
            self.entries[strip_chr_prefix(fields[0])] = (length, offset, bases, width)
        if build is not None:
            check_build(
                {name: entry[0] for name, entry in self.entries.items()},
                build,
                "Reference FASTA",
            )
            check_accessions(names, build, "Reference FASTA")
        self.compressed = path.suffix in (".gz", ".bgz")
        self.offsets = [0]
        self.compressed_offsets = [0]
        if self.compressed:
            gzi = Path(str(path) + ".gzi")
            if not gzi.is_file():
                raise UsageError("BGZF --ref needs an existing samtools .gzi index.")
            data = gzi.read_bytes()
            if len(data) < 8:
                raise WGSExtractError("Invalid reference .gzi index.")
            count = struct.unpack_from("<Q", data)[0]
            if len(data) != 8 + count * 16:
                raise WGSExtractError("Invalid reference .gzi index.")
            for n in range(count):
                compressed, uncompressed = struct.unpack_from("<QQ", data, 8 + n * 16)
                self.offsets.append(uncompressed)
                self.compressed_offsets.append(compressed)
        self.stream = path.open("rb")
        self.cache: OrderedDict[int, bytes] = OrderedDict()

    def close(self) -> None:
        self.stream.close()

    def base(self, chrom: str, pos: int) -> str:
        entry = self.entries.get(chrom)
        if entry is None or not 0 < pos <= entry[0]:
            return ""
        _, start, bases, width = entry
        offset = start + (pos - 1) // bases * width + (pos - 1) % bases
        if not self.compressed:
            self.stream.seek(offset)
            return self.stream.read(1).decode("ascii").upper()
        block = bisect.bisect_right(self.offsets, offset) - 1
        if block not in self.cache:
            compressed = self.compressed_offsets[block]
            self.stream.seek(compressed)
            size = (
                self.compressed_offsets[block + 1] - compressed
                if block + 1 < len(self.compressed_offsets)
                else -1
            )
            self.cache[block] = gzip.decompress(self.stream.read(size))
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
        self.cache.move_to_end(block)
        return chr(self.cache[block][offset - self.offsets[block]]).upper()
