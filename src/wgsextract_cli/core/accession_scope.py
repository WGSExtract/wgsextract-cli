"""Whether a run may read RefSeq and GenBank accessions as chromosome names.

A name alone does not say which file it came from, so the answer is decided once
for the run, from its input files, before the command starts. With one input
that mixes naming styles or builds, accessions are plain contig names for the
whole run.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from pathlib import Path

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.chromosomes import (
    accession_chromosome,
    accession_names_usable,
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
    ``arguments`` allow it. A nested command can only turn them off."""
    allowed = execution_context.current().accession_names and all(
        accession_names_usable(contig_names(path)) for path in _files(arguments)
    )
    return execution_context.bound(accession_names=allowed)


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
                    if (
                        path
                        and read_scope.may_follow(path)
                        and path.is_file()
                        and not execution_context.is_unapproved_online_only(path)
                    ):
                        yield path
                except (OSError, ValueError):  # such as text too long for a path
                    continue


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
    from wgsextract_cli.core.variant_files import (
        is_vcf_path,
        vcf_header_chromosomes,
        vcf_index_chromosomes,
    )

    name = path.name.lower()
    if name.endswith((".bam", ".cram")):
        if name.endswith(".cram"):
            from wgsextract_cli.core.alignment.cram_header import read_cram_header

            header = read_cram_header(path)
        else:
            header = read_header(path, "bam", bam_sequences=True)
        return [row["SN"] for row in header_sequences(header or "") if "SN" in row]
    fasta = name.endswith(_FASTA_SUFFIXES)
    consensus = is_cfasta_path(path)
    if is_vcf_path(path) or (name.endswith(".bgz") and not fasta and not consensus):
        kind = "bcf" if name.endswith(".bcf") else "vcf"
        declared = vcf_header_chromosomes(read_header(path, kind) or "")
        # The header need not declare the contigs its records use. Reading the
        # index starts a tool, so only when it could change the answer.
        if not declared or any(accession_chromosome(contig) for contig in declared):
            return [*declared, *vcf_index_chromosomes(path)]
        return declared
    if consensus:
        with ConsensusFastaReader(path) as reader:
            if reader.main_contigs:
                return list(reader.main_contigs)
            return [reader.header.name] if reader.header else []
    if fasta:
        index = Path(f"{path}.fai")
        if index.is_file():
            with index.open(encoding="utf-8") as lines:
                return [line.split("\t", 1)[0] for line in lines]
    return ()
