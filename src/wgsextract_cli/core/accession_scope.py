"""Whether a run may read RefSeq and GenBank accessions as chromosome names.

A name alone does not say which file it came from, so the answer is decided once
for the run, from its input files, before the command starts. With one input
that mixes naming styles or builds, accessions are plain contig names for the
whole run.
"""

from __future__ import annotations

import gzip
import logging
import re
import struct
import zlib
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from pathlib import Path

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.chromosomes import (
    accession_names_usable,
    is_primary_accession,
)

_FASTA_SUFFIXES = tuple(
    f".{name}{packed}"
    for name in ("fa", "fasta", "fna", "hfna")
    for packed in ("", ".gz", ".bgz")
)


def accession_scope(
    arguments: Mapping[str, object],
) -> AbstractContextManager[object]:
    """Run a command with accession names on only if all the files among its
    ``arguments`` allow it, and the command that started it, if any."""
    named = [n for n in (list(contig_names(p)) for p in _files(arguments)) if n]
    context = execution_context.current()
    allowed = (
        context.accession_names
        and not arguments.get("_no_accession_names")
        and all(map(accession_names_usable, named))
    )
    # Such a file alone would be read by its accessions, so what this run
    # measures in it must not be stored for other runs, nor theirs reused.
    misread = not allowed and any(map(_names_by_accession, named))
    return execution_context.bound(
        accession_names=allowed,
        share_measurements=context.share_measurements and not misread,
    )


def reads_differently(paths: Iterable[Path]) -> bool:
    """Whether this run, with accession names off, reads any of these files
    otherwise than a run of its own would."""
    if execution_context.current().accession_names:
        return False
    return any(
        _names_by_accession(list(contig_names(path)))
        for path in paths
        if _readable(path)
    )


def _names_by_accession(names: list[str]) -> bool:
    return accession_names_usable(names) and any(map(is_primary_accession, names))


def _files(arguments: Mapping[str, object]) -> Iterator[Path]:
    """The input files among a command's arguments. Outputs of an earlier run
    may exist too, so options named for the output are left out."""
    for name, value in arguments.items():
        if name.startswith(("_", "out")):
            continue
        for item in _values(value):
            # vcf compare takes LABEL=PATH; a path may hold an "=" itself.
            for text in dict.fromkeys((item, item.partition("=")[2])):
                path = Path(text).expanduser() if text else None
                try:
                    if path and _readable(path):
                        yield path
                except (OSError, ValueError):  # such as text too long for a path
                    continue


def _readable(path: Path) -> bool:
    return (
        read_scope.may_follow(path)
        and path.is_file()
        and not execution_context.is_unapproved_online_only(path)
    )


def _values(value: object) -> Iterator[str]:
    if isinstance(value, (str, Path)):
        yield str(value)
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _values(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _values(item)


def contig_names(path: Path) -> Iterable[str]:
    """The contigs a file declares, read without scanning its body. None for
    another kind of file, or one whose names can't be read here: the command
    reports an unreadable input itself."""
    try:
        return _contig_names(path)
    except Exception:
        logging.debug(f"Contig names of {path} not read", exc_info=True)
        return ()


def _contig_names(path: Path) -> Iterable[str]:
    from wgsextract_cli.core._header_parsing import header_sequences
    from wgsextract_cli.core.artifact_facts import read_header
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader, is_cfasta_path
    from wgsextract_cli.core.ref_library.metadata_io import read_fai_lengths
    from wgsextract_cli.core.variant_files import is_vcf_path, vcf_header_chromosomes

    name = path.name.lower()
    if name.endswith((".bam", ".cram")):
        if name.endswith(".cram"):
            from wgsextract_cli.core.alignment.cram_header import read_cram_header

            header = read_cram_header(path)
        else:
            header = read_header(path, "bam", bam_sequences=True)
        return [row["SN"] for row in header_sequences(header or "") if "SN" in row]
    if ".bfa" in Path(name).suffixes:  # has its own index inside
        gzi = Path(f"{path}.gzi")
        if gzi.exists() and not _readable(gzi):
            return ()
        with ConsensusFastaReader(path) as reader:
            return list(reader.main_contigs)
    if name.endswith(_FASTA_SUFFIXES) or is_cfasta_path(path):
        return read_fai_lengths(path) or _first_sequence(path)
    if is_vcf_path(path) or name.endswith(".bgz"):
        kind = "bcf" if name.endswith(".bcf") else "vcf"
        declared = vcf_header_chromosomes(read_header(path, kind) or "")
        # The header need not declare every contig its records use.
        try:
            return [*declared, *_indexed_names(path)]
        except (EOFError, OSError, ValueError, struct.error, zlib.error):
            return declared  # a damaged index doesn't hide what the header says
    return ()


def _first_sequence(path: Path) -> list[str]:
    """The first sequence of a FASTA without a readable index."""
    with path.open("rb") as raw:
        packed = raw.read(2) == b"\x1f\x8b"
        raw.seek(0)
        start = (gzip.GzipFile(fileobj=raw) if packed else raw).read(65536)
    names = re.findall(rb"^>(\S+)", start, flags=re.MULTILINE)
    return [name.decode() for name in names[:1]]


def _indexed_names(path: Path) -> list[str]:
    """The contigs at the start of a VCF's .tbi or .csi. A BCF's index has
    none: its header must declare them all."""
    from wgsextract_cli.core.variant_index_paths import variant_index_candidates

    for index in variant_index_candidates(path):
        if not _readable(index):
            continue
        with gzip.open(index) as stream:
            if stream.read(4) == b"CSI\1":
                *_, length = struct.unpack("<3i", stream.read(12))
                if length < 28:
                    return []
            else:
                stream.read(4)  # the number of contigs
            *_, length = struct.unpack("<7i", stream.read(28))
            return [
                n.decode()
                for n in stream.read(min(max(length, 0), 1 << 20)).split(b"\0")
                if n
            ]
    return []
