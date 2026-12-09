"""Bounded local FASTA metadata for preflight; never follow header URIs."""

from itertools import islice
from pathlib import Path

from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import (
    is_fasta_path,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.bounded import (
    MAX_INDEX_BYTES,
    BoundedCramReference,
    IndexStatus,
    read_bounded_fai,
    read_bounded_metadata,
    resolve_bounded_cram_source,
)
from wgsextract_cli.core.ref_library.resolver import reference_search_dirs
from wgsextract_cli.core.variant_files import match_chromosome_name

from .operations import PathGuard
from .preflight_analysis_data import Asset
from .repair_hints import fasta_index_hint, fasta_sidecars, reference_download_hint
from .transport import Diagnostic

_MAX_REFERENCE_METADATA = MAX_INDEX_BYTES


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


def read_bounded_fai_lengths(
    reference: Path, guard: PathGuard
) -> tuple[IndexStatus, dict[str, int]]:
    """Read a FASTA's .fai contig lengths only when allowed and within 8 MiB."""
    return read_bounded_fai(
        reference, allowed=guard.allows, max_bytes=_MAX_REFERENCE_METADATA
    )


def cram_source_reference(
    specified: Path | None,
    lengths: dict[str, int],
    sequences: list[dict[str, str]],
    guard: PathGuard,
) -> BoundedCramReference:
    """Bounded, execution-equivalent CRAM source FASTA lookup for ``base_args()``.

    Accepts a library FASTA whose contig dictionary is a superset of the CRAM's
    ``@SQ`` dictionary (e.g. a Y/MT-only CRAM decoded by a full GRCh38 FASTA)
    when ``base_args()`` -> ``ReferenceLibrary`` selects that FASTA and every
    input contig matches in length and M5. Stops with ``uninspectable_index``
    if an earlier candidate index exceeds the 8 MiB inspection bound or cannot
    be read.
    """
    return resolve_bounded_cram_source(
        specified,
        lengths,
        sequences,
        allowed=guard.allows,
        max_bytes=_MAX_REFERENCE_METADATA,
    )


def _reference_metadata(
    reference: Path, guard: PathGuard | None
) -> tuple[dict[str, int], list[dict[str, str]]]:
    lengths, sequences, _ = read_bounded_metadata(
        reference,
        # An online-only index reads as absent rather than downloading it.
        allowed=lambda path: _allows(guard, path) and not is_cloud_offline_path(path),
        max_bytes=_MAX_REFERENCE_METADATA,
    )
    return lengths, sequences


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
