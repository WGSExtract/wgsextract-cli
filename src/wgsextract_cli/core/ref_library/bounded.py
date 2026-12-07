"""Bounded local FASTA index inspection and execution-equivalent CRAM lookup."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from itertools import islice
from os import fspath
from pathlib import Path
from typing import Literal, NamedTuple

from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
    canonical_build,
)
from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES, REFERENCE_MODELS
from wgsextract_cli.core.paths import PathInput
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    is_fasta_path,
    reference_dict_path,
    reference_genomes_dir,
    select_reference_fasta,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.resolver import library_roots

MAX_INDEX_BYTES = 8 << 20
IndexStatus = Literal["missing", "ok", "uninspectable"]


class BoundedCramReference(NamedTuple):
    """Result of bounded, execution-equivalent CRAM source FASTA lookup."""

    fasta: Path | None
    lengths: dict[str, int]
    dictionary: list[dict[str, str]]
    uninspectable_index: Path | None = None


def _read_bounded_text(
    path: Path,
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> tuple[IndexStatus, str]:
    """Read a text index file only when allowed, regular and within ``max_bytes``.

    Never opens a file whose ``stat().st_size`` exceeds ``max_bytes``.
    """
    if not allowed(path):
        return "missing", ""
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return "missing", ""
    except OSError:
        return "uninspectable", ""
    if stat.S_ISDIR(st.st_mode):
        return "missing", ""
    if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        return "uninspectable", ""
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
    except FileNotFoundError:
        return "missing", ""
    except OSError:
        return "uninspectable", ""
    if len(raw) > max_bytes:
        return "uninspectable", ""
    try:
        return "ok", raw.decode("utf-8")
    except UnicodeDecodeError:
        return "ok", ""


def read_bounded_fai(
    reference: Path,
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> tuple[IndexStatus, dict[str, int]]:
    """Read a FASTA's ``.fai`` contig lengths without opening oversized files."""
    status, text = _read_bounded_text(
        Path(f"{reference}.fai"), allowed=allowed, max_bytes=max_bytes
    )
    if status != "ok" or not text:
        return status, {}
    lengths: dict[str, int] = {}
    try:
        for line in text.splitlines():
            cols = line.split("\t")
            if len(cols) >= 2:
                lengths[cols[0]] = int(cols[1])
    except ValueError:
        return "ok", {}
    return "ok", lengths


def read_bounded_dict(
    reference: Path,
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> tuple[IndexStatus, list[dict[str, str]]]:
    """Read a FASTA's ``.dict`` sequence rows without opening oversized files."""
    status, text = _read_bounded_text(
        Path(reference_dict_path(reference)), allowed=allowed, max_bytes=max_bytes
    )
    if status != "ok" or not text:
        return status, []
    return "ok", header_sequences(text)


def read_bounded_metadata(
    reference: Path,
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> tuple[dict[str, int], list[dict[str, str]], Path | None]:
    """Read bounded ``.fai`` lengths and ``.dict`` rows for ``reference``."""
    dict_status, dictionary = read_bounded_dict(
        reference, allowed=allowed, max_bytes=max_bytes
    )
    fai_status, lengths = read_bounded_fai(
        reference, allowed=allowed, max_bytes=max_bytes
    )
    uninspectable: Path | None = None
    if fai_status == "uninspectable":
        uninspectable = Path(f"{reference}.fai")
    elif dict_status == "uninspectable":
        uninspectable = Path(reference_dict_path(reference))
    if not lengths and dictionary:
        lengths = {
            row["SN"]: int(row["LN"])
            for row in dictionary
            if "SN" in row and row.get("LN", "").isdigit()
        }
    return lengths, dictionary, uninspectable


def _cram_reference_incompatible(
    sequences: list[dict[str, str]],
    lengths: dict[str, int],
    ref_lengths: dict[str, int],
    dictionary: list[dict[str, str]],
) -> bool:
    if sequences:
        try:
            return bool(
                alignment_reference_problems(
                    sequences,
                    ref_lengths,
                    dictionary,
                    allow_reference_subset=False,
                )
            )
        except (KeyError, ValueError):
            return True
    return any(ref_lengths.get(name) != ln for name, ln in lengths.items())


def _default_library_fasta(
    genome_dirs: list[Path],
    candidates: list[Path],
    specified: Path | None,
    allowed: Callable[[Path], bool],
) -> Path | None:
    """Mirror ``ReferenceLibrary._default_fasta()`` within bounded rules."""
    for folder in genome_dirs:
        for file_name in REF_GENOME_FILENAMES.values():
            potential = folder / file_name
            if allowed(potential) and potential.is_file():
                return potential
    chosen = select_reference_fasta(
        [str(candidate) for candidate in candidates],
        str(specified) if specified is not None else None,
    )
    return Path(chosen) if chosen else None


def _reresolve_for_known_signature(
    selected: Path,
    known: dict[str, int],
    dictionary: list[dict[str, str]],
    lengths: dict[str, int],
    genome_dirs: list[Path],
    allowed: Callable[[Path], bool],
    max_bytes: int,
) -> BoundedCramReference:
    """Mirror ``ReferenceLibrary._reresolve_fasta_for_build()`` for known signatures."""
    model = REFERENCE_MODELS.get(sequence_signature(lengths))
    target = canonical_build(model[0]) if model else None
    if not target:
        return BoundedCramReference(selected, known, dictionary)
    path_build = build_from_chr1_length(known) or build_from_path(selected.name)
    if not path_build or path_build == target:
        return BoundedCramReference(selected, known, dictionary)
    for folder in genome_dirs:
        for key, file_name in REF_GENOME_FILENAMES.items():
            if build_from_path(f"{key} {file_name}") != target:
                continue
            potential = folder / file_name
            if allowed(potential) and potential.is_file():
                ref_lengths, ref_dict, uninspectable = read_bounded_metadata(
                    potential, allowed=allowed, max_bytes=max_bytes
                )
                if uninspectable is not None:
                    return BoundedCramReference(
                        None, {}, [], uninspectable_index=uninspectable
                    )
                return BoundedCramReference(potential, ref_lengths, ref_dict)
    return BoundedCramReference(None, {}, [])


def resolve_bounded_cram_source(
    specified: PathInput | None,
    lengths: dict[str, int],
    sequences: list[dict[str, str]],
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> BoundedCramReference:
    """Bounded, execution-equivalent CRAM source FASTA lookup for ``base_args()``.

    Mirrors ``ReferenceLibrary``'s signature scan, default-FASTA fallback and
    build re-resolution without opening any ``.fai`` or ``.dict`` larger than
    ``max_bytes``. When a candidate's existing index exceeds ``max_bytes`` or
    cannot be read, stops immediately and returns an unconfirmed result naming
    ``uninspectable_index`` rather than skipping to a later FASTA that
    execution's unbounded lookup might not choose.
    """
    expanded = Path(os.path.expanduser(fspath(specified))) if specified else None
    if expanded is not None:
        if not allowed(expanded):
            return BoundedCramReference(None, {}, [])
        if expanded.is_file():
            ref_lengths, ref_dict, uninspectable = read_bounded_metadata(
                expanded, allowed=allowed, max_bytes=max_bytes
            )
            return BoundedCramReference(
                expanded, ref_lengths, ref_dict, uninspectable_index=uninspectable
            )
    if not lengths:
        return BoundedCramReference(None, {}, [])
    roots = library_roots(expanded)
    if roots.fasta:
        fasta = Path(roots.fasta)
        if not allowed(fasta) or not fasta.is_file():
            return BoundedCramReference(None, {}, [])
        ref_lengths, ref_dict, uninspectable = read_bounded_metadata(
            fasta, allowed=allowed, max_bytes=max_bytes
        )
        return BoundedCramReference(
            fasta, ref_lengths, ref_dict, uninspectable_index=uninspectable
        )
    if not roots.root:
        return BoundedCramReference(None, {}, [])
    library = Path(roots.root)
    genome_dirs = [
        folder
        for folder in dict.fromkeys((library, Path(reference_genomes_dir(library))))
        if allowed(folder) and folder.is_dir()
    ]
    if not genome_dirs:
        return BoundedCramReference(None, {}, [])

    target_signature = sequence_signature(lengths)
    candidates: list[Path] = []
    signature_selected: Path | None = None
    signature_lengths: dict[str, int] = {}
    for folder in genome_dirs:
        try:
            entries = sorted(islice(folder.iterdir(), 256))
        except OSError:
            continue
        for candidate in entries:
            if (
                not is_fasta_path(candidate)
                or not allowed(candidate)
                or not candidate.is_file()
            ):
                continue
            candidates.append(candidate)
            fai_status, fai_lengths = read_bounded_fai(
                candidate, allowed=allowed, max_bytes=max_bytes
            )
            if fai_status == "uninspectable":
                return BoundedCramReference(
                    None,
                    {},
                    [],
                    uninspectable_index=Path(f"{candidate}.fai"),
                )
            if fai_lengths and sequence_signature(fai_lengths) == target_signature:
                signature_selected = candidate
                signature_lengths = fai_lengths
                break
        if signature_selected is not None:
            break

    if signature_selected is not None:
        dict_status, dictionary = read_bounded_dict(
            signature_selected, allowed=allowed, max_bytes=max_bytes
        )
        if dict_status == "uninspectable":
            return BoundedCramReference(
                None,
                {},
                [],
                uninspectable_index=Path(reference_dict_path(signature_selected)),
            )
        if not signature_lengths or _cram_reference_incompatible(
            sequences, lengths, signature_lengths, dictionary
        ):
            return BoundedCramReference(None, {}, [])
        return BoundedCramReference(signature_selected, signature_lengths, dictionary)

    selected = _default_library_fasta(genome_dirs, candidates, expanded, allowed)
    if selected is None:
        return BoundedCramReference(None, {}, [])
    known, dictionary, uninspectable = read_bounded_metadata(
        selected, allowed=allowed, max_bytes=max_bytes
    )
    if uninspectable is not None:
        return BoundedCramReference(None, {}, [], uninspectable_index=uninspectable)
    resolved = _reresolve_for_known_signature(
        selected, known, dictionary, lengths, genome_dirs, allowed, max_bytes
    )
    if resolved.uninspectable_index is not None:
        return resolved
    if resolved.fasta is None or not resolved.lengths:
        return BoundedCramReference(None, {}, [])
    if _cram_reference_incompatible(
        sequences, lengths, resolved.lengths, resolved.dictionary
    ):
        return BoundedCramReference(None, {}, [])
    return resolved
