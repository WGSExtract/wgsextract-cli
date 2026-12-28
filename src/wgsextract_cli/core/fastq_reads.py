"""Where a FASTQ read came from: its sequencing run, lane and mate, from its
name; and the FASTQ files of one sample, from their file names."""

from __future__ import annotations

import gzip
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.utils import WGSExtractError

# Casava 1.8+: instrument:run:flowcell:lane:tile:x:y; earlier Illumina names
# are instrument:lane:tile:x:y and carry no flowcell.
ILLUMINA_NAME = re.compile(
    r"^[^:\s]+:\d+:(?P<flowcell>[^:\s]+):(?P<lane>\d+):\d+:\d+:\d+(?=$|[\s#/])"
)
OLD_ILLUMINA_NAME = re.compile(
    r"^(?P<flowcell>[^:\s]+):(?P<lane>\d+):\d+:\d+:\d+(?=$|[\s#/])"
)
# MGI/DNBSEQ: flowcell, L<lane>, C<column>R<row>, then the read number.
MGI_NAME = re.compile(r"(?:^|_)(?P<flowcell>[A-Z0-9]+?)L(?P<lane>\d)C\d{3}R\d{3}")
# Casava's comment "1:N:0:INDEX", or a /1 /2 suffix on the name.
_COMMENT_MATE = re.compile(r"^(?P<mate>[12]):[YN]:")
_SUFFIX_MATE = re.compile(r"/(?P<mate>[12])$")

FASTQ_SUFFIXES = (
    ".fastq.gz",
    ".fq.gz",
    ".fastq.bgz",
    ".fq.bgz",
    ".fastq.bgzf",
    ".fq.bgzf",
    ".fastq",
    ".fq",
)


@dataclass(frozen=True)
class ReadOrigin:
    """A read's flowcell (its run), lane and mate (1, 2), where its name says."""

    run: str | None
    lane: int | None
    mate: int | None


def read_origin(header: str) -> ReadOrigin:
    """The origin a FASTQ header line (with or without its @) names."""
    header = header.removeprefix("@").rstrip("\r\n")
    name, _, comment = _split_header(header)
    mate_match = _COMMENT_MATE.match(comment) or _SUFFIX_MATE.search(name)
    mate = int(mate_match["mate"]) if mate_match else None
    match = (
        ILLUMINA_NAME.match(name)
        or OLD_ILLUMINA_NAME.match(name)
        or MGI_NAME.search(name)
    )
    if not match:
        return ReadOrigin(None, None, mate)
    return ReadOrigin(match["flowcell"], int(match["lane"]), mate)


def _split_header(header: str) -> tuple[str, str, str]:
    for separator in (" ", "\t"):
        if separator in header:
            name, comment = header.split(separator, 1)
            return name, separator, comment
    return header, "", ""


def is_fastq_path(path: PathInput) -> bool:
    """Whether ``path`` has a recognised FASTQ file suffix."""
    return Path(path).name.lower().endswith(FASTQ_SUFFIXES)


def fastq_stem(path: PathInput) -> str:
    """The file name without its FASTQ suffix (sample_R1.fastq.gz: sample_R1)."""
    name = Path(path).name
    lower = name.lower()
    for suffix in FASTQ_SUFFIXES:
        if lower.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


# File-name tokens of one sample's FASTQs: read (_R1, _1, .R1), lane (_L001,
# _L01, _L1) and Illumina's chunk (_001), each between separators.
_READ_TOKEN = re.compile(r"(?<=[._])R?(?P<mate>[12])(?=$|[._])")
_LANE_TOKEN = re.compile(r"(?<=[._])L(?P<lane>\d{1,3})(?=$|[._])")
_CHUNK_TOKEN = re.compile(r"(?<=_)(?P<chunk>\d{3})$")


@dataclass(frozen=True)
class FastqFile:
    """One FASTQ of a sample, with what its name and first read tell."""

    path: Path
    family: str  # the stem with the read, lane and chunk tokens taken out
    mate: int | None
    # The file name's read token: a Casava header says 1:N: on single-end
    # reads too, so only the name tells a lone R1 from a single-end file.
    name_mate: int | None
    lane: int | None
    chunk: int
    run: str | None

    @property
    def gzipped(self) -> bool:
        with open(self.path, "rb") as stream:
            return stream.read(2) == b"\x1f\x8b"


_INTERLEAVED_TOKEN = re.compile(r"[._]interleaved$", re.IGNORECASE)


def _parse_name(stem: str) -> tuple[str, int | None, int | None, int]:
    stem = _INTERLEAVED_TOKEN.sub("", stem)
    chunk = 0
    if m := _CHUNK_TOKEN.search(stem):
        chunk, stem = int(m["chunk"]), stem[: m.start()].rstrip("_")
    mate = None
    if matches := list(_READ_TOKEN.finditer(stem)):
        m = matches[-1]
        mate = int(m["mate"])
        stem = (stem[: m.start() - 1] + stem[m.end() :]).strip("._")
    lane = None
    if m := _LANE_TOKEN.search(stem):
        lane = int(m["lane"])
        stem = (stem[: m.start() - 1] + stem[m.end() :]).strip("._")
    return stem, mate, lane, chunk


def fastq_family(path: PathInput) -> str:
    """The sample name a FASTQ's file name gives, without its read, lane and
    chunk tokens (sample_S1_L001_R1_001.fastq.gz: sample_S1)."""
    return _parse_name(fastq_stem(path))[0]


def describe_fastq(path: PathInput) -> FastqFile:
    """What a FASTQ's name and first read say about it: the first read wins
    for run, lane and mate, as file names are less reliable."""
    path = Path(path)
    family, mate, lane, chunk = _parse_name(fastq_stem(path))
    first = first_header(path)
    origin = read_origin(first) if first else ReadOrigin(None, None, None)
    return FastqFile(
        path=path,
        family=family,
        mate=origin.mate or mate,
        name_mate=mate,
        lane=origin.lane if origin.lane is not None else lane,
        chunk=chunk,
        run=origin.run,
    )


def sibling_paths(path: PathInput) -> list[Path]:
    """The FASTQ paths beside ``path`` whose names differ from its name only
    in the read, lane and chunk tokens, ``path`` among them. Decided by name
    alone, opening nothing, so a server can check each before it is read."""
    path = Path(path)
    family = _parse_name(fastq_stem(path))[0]
    try:
        entries = sorted(path.parent.iterdir())
    except OSError:
        return [path]
    found = [
        candidate
        for candidate in entries
        if candidate.name.lower().endswith(FASTQ_SUFFIXES)
        and _parse_name(fastq_stem(candidate))[0] == family
    ]
    if not found:
        return [path]
    if not any(candidate == path for candidate in found):
        found = sorted([*found, path])
    return found


def sample_fastqs(
    path: PathInput, *, paths: Sequence[Path] | None = None
) -> list[FastqFile]:
    """All of one sample's FASTQs (``sibling_paths``), described."""
    candidates = sibling_paths(path) if paths is None else paths
    return [
        describe_fastq(candidate) for candidate in candidates if candidate.is_file()
    ]


def open_fastq(path: PathInput) -> IO[str]:
    """A FASTQ's text, gzip/BGZF or plain, decided by its content."""
    with open(path, "rb") as stream:
        gzipped = stream.read(2) == b"\x1f\x8b"
    if gzipped:
        return gzip.open(path, "rt", encoding="ascii", errors="replace", newline="")
    return open(path, encoding="ascii", errors="replace", newline="")


def first_header(path: PathInput) -> str:
    try:
        with open_fastq(path) as handle:
            return handle.readline().rstrip("\r\n")
    except (OSError, EOFError) as e:
        raise WGSExtractError(f"Could not read FASTQ {path}: {e}") from e


def fastq_records(handle: IO[str], path: PathInput) -> Iterator[list[str]]:
    """Each record's four lines, newline included; a truncated record is an error."""
    while True:
        header = handle.readline()
        if not header:
            return
        record = [header, handle.readline(), handle.readline(), handle.readline()]
        if (
            not header.startswith("@")
            or not header[1:].split()
            or not record[3]
            or not record[2].startswith("+")
        ):
            raise WGSExtractError(
                f"{Path(path).name} is not a valid FASTQ near read "
                f"{header.strip()[:60]!r}."
            )
        if not record[3].endswith("\n"):
            record[3] += "\n"  # the file's last line, unterminated
        yield record
