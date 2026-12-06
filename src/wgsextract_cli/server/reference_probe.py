"""Bounded local FASTA metadata for preflight; never follow header URIs."""

import os
from itertools import islice
from os import fspath
from pathlib import Path

from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
    canonical_build,
)
from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES, REFERENCE_MODELS
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    is_fasta_path,
    read_fai_lengths,
    reference_dict_path,
    reference_genomes_dir,
    resolve_reference_library,
    select_reference_fasta,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.variant_files import match_chromosome_name

from .operations import PathGuard
from .preflight_analysis_data import Asset
from .repair_hints import fasta_index_hint, fasta_sidecars, reference_download_hint
from .transport import Diagnostic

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


def local_reference(
    specified: Path | None,
    input_path: Path,
    lengths: dict[str, int],
    sequences: list[dict[str, str]],
    guard: PathGuard,
    *,
    allow_subset: bool = False,
) -> tuple[Path | None, dict[str, int], list[dict[str, str]]]:
    if specified is not None:
        if not guard.allows(specified):
            return None, {}, []
        if specified.is_file():
            return specified, *_reference_metadata(specified, guard)
    if not lengths:
        return None, {}, []
    library = specified or Path(resolve_reference_library())
    parents = (input_path.parent, library, Path(reference_genomes_dir(library)))
    for folder in dict.fromkeys(parents):
        if not guard.allows(folder) or not folder.is_dir():
            continue
        try:
            for candidate in islice(folder.iterdir(), 256):
                if (
                    not is_fasta_path(candidate)
                    or not guard.allows(candidate)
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


def read_bounded_fai_lengths(reference: Path, guard: PathGuard) -> dict[str, int]:
    """Read a FASTA's .fai contig lengths only when allowed and within 8 MiB."""
    fai = Path(f"{reference}.fai")
    return read_fai_lengths(reference) if _inspectable(fai, guard) else {}


def _default_library_fasta(
    genome_dirs: list[Path],
    candidates: list[Path],
    specified: Path | None,
    guard: PathGuard,
) -> Path | None:
    """Mirror ``ReferenceLibrary._default_fasta()`` within bounded preflight rules."""
    for folder in genome_dirs:
        for file_name in REF_GENOME_FILENAMES.values():
            potential = folder / file_name
            if guard.allows(potential) and potential.is_file():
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
    guard: PathGuard,
) -> tuple[Path | None, dict[str, int], list[dict[str, str]]]:
    """Mirror ``ReferenceLibrary._reresolve_fasta_for_build()`` for known signatures."""
    model = REFERENCE_MODELS.get(sequence_signature(lengths))
    target = canonical_build(model[0]) if model else None
    if not target:
        return selected, known, dictionary
    path_build = build_from_chr1_length(known) or build_from_path(selected.name)
    if not path_build or path_build == target:
        return selected, known, dictionary
    for folder in genome_dirs:
        for key, file_name in REF_GENOME_FILENAMES.items():
            if build_from_path(f"{key} {file_name}") != target:
                continue
            potential = folder / file_name
            if guard.allows(potential) and potential.is_file():
                return potential, *_reference_metadata(potential, guard)
    return None, {}, []


def cram_source_reference(
    specified: Path | None,
    lengths: dict[str, int],
    sequences: list[dict[str, str]],
    guard: PathGuard,
) -> tuple[Path | None, dict[str, int], list[dict[str, str]]]:
    """Bounded, execution-equivalent CRAM source FASTA lookup for ``base_args()``.

    Accepts a library FASTA whose contig dictionary is a superset of the CRAM's
    ``@SQ`` dictionary (e.g. a Y/MT-only CRAM decoded by a full GRCh38 FASTA)
    when ``base_args()`` -> ``ReferenceLibrary`` selects that FASTA and every
    input contig matches in length and M5.
    """
    expanded = Path(os.path.expanduser(fspath(specified))) if specified else None
    if expanded is not None:
        if not guard.allows(expanded):
            return None, {}, []
        if expanded.is_file():
            return expanded, *_reference_metadata(expanded, guard)
    if not lengths:
        return None, {}, []
    roots = library_roots(expanded)
    if roots.fasta:
        fasta = Path(roots.fasta)
        if not guard.allows(fasta) or not fasta.is_file():
            return None, {}, []
        return fasta, *_reference_metadata(fasta, guard)
    if not roots.root:
        return None, {}, []
    library = Path(roots.root)
    genome_dirs = [
        folder
        for folder in dict.fromkeys((library, Path(reference_genomes_dir(library))))
        if guard.allows(folder) and folder.is_dir()
    ]
    if not genome_dirs:
        return None, {}, []

    target_signature = sequence_signature(lengths)
    candidates: list[Path] = []
    signature_selected: Path | None = None
    for folder in genome_dirs:
        try:
            entries = sorted(islice(folder.iterdir(), 256))
        except OSError:
            continue
        for candidate in entries:
            if (
                not is_fasta_path(candidate)
                or not guard.allows(candidate)
                or not candidate.is_file()
            ):
                continue
            candidates.append(candidate)
            fai_lengths = read_bounded_fai_lengths(candidate, guard)
            if fai_lengths and sequence_signature(fai_lengths) == target_signature:
                signature_selected = candidate
                break
        if signature_selected is not None:
            break

    if signature_selected is not None:
        known, dictionary = _reference_metadata(signature_selected, guard)
        if not known or reference_incompatible(
            sequences, lengths, known, dictionary, allow_subset=False
        ):
            return None, {}, []
        return signature_selected, known, dictionary

    selected = _default_library_fasta(genome_dirs, candidates, expanded, guard)
    if selected is None:
        return None, {}, []
    known, dictionary = _reference_metadata(selected, guard)
    selected, known, dictionary = _reresolve_for_known_signature(
        selected, known, dictionary, lengths, genome_dirs, guard
    )
    if selected is None or not known:
        return None, {}, []
    if reference_incompatible(
        sequences, lengths, known, dictionary, allow_subset=False
    ):
        return None, {}, []
    return selected, known, dictionary


def _reference_metadata(
    reference: Path, guard: PathGuard
) -> tuple[dict[str, int], list[dict[str, str]]]:
    dictionary = Path(reference_dict_path(reference))
    sequences = []
    if _inspectable(dictionary, guard):
        try:
            with dictionary.open(encoding="utf-8") as stream:
                sequences = header_sequences(stream.read(_MAX_REFERENCE_METADATA))
        except (OSError, UnicodeError):
            pass
    lengths = read_bounded_fai_lengths(reference, guard)
    return lengths or {
        row["SN"]: int(row["LN"])
        for row in sequences
        if "SN" in row and row.get("LN", "").isdigit()
    }, sequences


def t2t_diagnostics(
    path: Path,
    specified: Path | None,
    guard: PathGuard,
    prerequisites: set[Asset],
) -> list[Diagnostic]:
    """Check that T2T CHM13 v2.0 is installed and indexed for YFull realignment."""
    from wgsextract_cli.commands._extract_yfull import (
        T2T_CODE,
        T2T_FASTA,
        find_t2t_reference,
    )
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes

    fasta = find_t2t_reference(specified, allowed=guard.allows)
    if fasta is None:
        urls = tuple(
            str(row["url"])
            for row in get_available_genomes()
            if row.get("code") == T2T_CODE and row.get("url")
        )
        prerequisites.add(Asset(T2T_CODE, urls))
        repair = reference_download_hint(path, T2T_CODE)
        return [
            {
                "code": "reference_unconfirmed",
                "field": "ref",
                "severity": "error",
                "message": (
                    f"T2T CHM13 v2.0 ({T2T_FASTA}) is not installed. "
                    "Download it from Reference data to realign Y and mtDNA reads for YFull."
                ),
                "path": str(path),
                "repair_op": repair["op"],
                "repair": repair,
            }
        ]
    sidecars = fasta_sidecars(fasta)
    if not sidecars:
        return [
            {
                "code": "reference_metadata_unavailable",
                "field": "ref",
                "severity": "error",
                "message": (
                    f"T2T CHM13 v2.0 ({T2T_FASTA}) cannot be indexed in place "
                    "(it may be ordinary gzip instead of BGZF, or unreadable). "
                    "Recompress it as BGZF or decompress it, or reinstall "
                    f"{T2T_CODE} from Reference data."
                ),
                "path": str(fasta),
            }
        ]
    missing = [
        item.name for item in sidecars if not guard.allows(item) or not item.is_file()
    ]
    if missing:
        issue: Diagnostic = {
            "code": "reference_metadata_unavailable",
            "field": "ref",
            "severity": "error",
            "message": f"T2T CHM13 v2.0 ({T2T_FASTA}) is missing local sidecars: {', '.join(missing)}.",
            "path": str(fasta),
        }
        if index_repair := fasta_index_hint(fasta, guard):
            issue["repair_op"] = index_repair["op"]
            issue["repair"] = index_repair
        return [issue]
    return []


def _inspectable(path: Path, guard: PathGuard) -> bool:
    try:
        return (
            guard.allows(path)
            and path.is_file()
            and path.stat().st_size <= _MAX_REFERENCE_METADATA
        )
    except OSError:
        return False
