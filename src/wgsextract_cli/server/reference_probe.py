"""Bounded local FASTA metadata for preflight; never follow header URIs."""

from itertools import islice
from pathlib import Path

from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.ref_library.assets import (
    header_sequences,
    is_fasta_path,
    read_fai_lengths,
    reference_dict_path,
    reference_genomes_dir,
    resolve_reference_library,
)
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


def _reference_metadata(
    reference: Path, guard: PathGuard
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


def local_t2t_reference(specified: Path | None, guard: PathGuard) -> Path | None:
    """Installed T2T CHM13 v2.0 FASTA in the reference library; never another build."""
    from wgsextract_cli.commands._extract_yfull import T2T_FASTA

    libraries = [resolve_reference_library()]
    if specified is not None and guard.allows(specified) and specified.is_dir():
        libraries.insert(0, str(specified))
    folders = [Path(reference_genomes_dir(lib)) for lib in libraries]
    if specified is not None and guard.allows(specified) and specified.is_dir():
        folders.insert(0, specified)
    for folder in dict.fromkeys(folders):
        candidate = folder / T2T_FASTA
        if guard.allows(candidate) and candidate.is_file():
            return candidate
    return None


def t2t_diagnostics(
    path: Path,
    specified: Path | None,
    guard: PathGuard,
    prerequisites: set[Asset],
) -> list[Diagnostic]:
    """Check that T2T CHM13 v2.0 is installed and indexed for YFull realignment."""
    from wgsextract_cli.commands._extract_yfull import T2T_CODE, T2T_FASTA
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes

    fasta = local_t2t_reference(specified, guard)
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
    missing = [
        item.name
        for item in fasta_sidecars(fasta)
        if guard.allows(item) and not item.exists()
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
