"""Bounded local FASTA metadata for preflight; never follow header URIs."""

import stat
from itertools import islice
from pathlib import Path

from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    is_fasta_path,
    read_fai_lengths,
    reference_dict_path,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.resolver import reference_search_dirs
from wgsextract_cli.core.variant_files import match_chromosome_name

from .operations import PathGuard

_MAX_REFERENCE_METADATA = 8 << 20


def reference_incompatible(
    sequences: list[dict[str, str]],
    lengths: dict[str, int],
    reference_lengths: dict[str, int],
    dictionary: list[dict[str, str]],
    *,
    allow_subset: bool = False,
) -> bool:
    if sequences:
        if allow_subset and not lengths.keys() & reference_lengths.keys():
            return True
        try:
            return bool(
                alignment_reference_problems(
                    sequences,
                    reference_lengths,
                    dictionary,
                    allow_reference_subset=allow_subset,
                )
            )
        except (KeyError, ValueError):
            return False
    overlapping = [
        (other, length)
        for name, length in lengths.items()
        if (other := match_chromosome_name(name, reference_lengths)) is not None
    ]
    return (allow_subset and not overlapping) or any(
        reference_lengths[other] != length for other, length in overlapping
    )


def _allows(guard: PathGuard | None, path: Path) -> bool:
    return guard is None or guard.allows(path)


def local_reference(
    specified: Path | None,
    input_path: Path,
    lengths: dict[str, int],
    sequences: list[dict[str, str]],
    guard: PathGuard | None,
    *,
    allow_subset: bool = False,
) -> tuple[Path | None, dict[str, int], list[dict[str, str]]]:
    if specified is not None:
        if not _allows(guard, specified):
            return None, {}, []
        if specified.is_file():
            return specified, *_reference_metadata(specified, guard)
    if not lengths:
        return None, {}, []
    library = specified or Path(resolve_reference_library())
    parents = tuple(
        Path(folder) for folder in reference_search_dirs(library, input_path)
    )
    for folder in parents:
        if not _allows(guard, folder) or not folder.is_dir():
            continue
        try:
            for candidate in islice(sorted(folder.iterdir()), 256):
                if (
                    not is_fasta_path(candidate)
                    or not _allows(guard, candidate)
                    or not candidate.is_file()
                ):
                    continue
                known, dictionary = _reference_metadata(candidate, guard)
                if (
                    (known == lengths or allow_subset)
                    and known
                    and not reference_incompatible(
                        sequences, lengths, known, dictionary, allow_subset=allow_subset
                    )
                ):
                    return candidate, known, dictionary
        except OSError:
            continue
    return None, {}, []


def _reference_metadata(
    reference: Path, guard: PathGuard | None
) -> tuple[dict[str, int], list[dict[str, str]]]:
    fai = Path(f"{reference}.fai")
    dictionary = Path(reference_dict_path(reference))
    sequences = []
    if _inspectable(dictionary, guard):
        try:
            with dictionary.open(encoding="utf-8") as stream:
                sequences = header_sequences(stream.read(_MAX_REFERENCE_METADATA))
        except (OSError, UnicodeError):
            pass
    lengths = read_fai_lengths(reference) if _inspectable(fai, guard) else {}
    return lengths or {
        row["SN"]: int(row["LN"])
        for row in sequences
        if "SN" in row and row.get("LN", "").isdigit()
    }, sequences


def _inspectable(path: Path, guard: PathGuard | None) -> bool:
    try:
        info = path.stat()
        return (
            _allows(guard, path)
            and stat.S_ISREG(info.st_mode)
            and not is_cloud_offline(info)
            and info.st_size <= _MAX_REFERENCE_METADATA
        )
    except OSError:
        return False
