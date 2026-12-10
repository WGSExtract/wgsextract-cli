"""Bounded local FASTA index reads and the CRAM source FASTA preflight confirms."""

from __future__ import annotations

import stat
from collections.abc import Callable
from pathlib import Path
from typing import Literal, NamedTuple

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.paths import PathInput, expand_path, is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    header_sequences,
    library_fasta_by_signature,
    reference_dict_path,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import resolve_metadata_reference
from wgsextract_cli.core.variant_files import calculate_bam_md5

_PROBE = ReferenceProbe()
MAX_INDEX_BYTES = _PROBE.max_index_bytes
IndexStatus = Literal["missing", "ok", "uninspectable"]


class ProbedReference(NamedTuple):
    """The worker's FASTA as preflight confirmed it, with its bounded local
    ``.fai`` lengths and ``.dict`` rows; else ``unconfirmed``, the index or
    folder beyond the probe's bounds, if one stopped it. ``needs_records``
    is an input VCF whose records may swap ``fasta``, a guess (see
    ``ReferenceSelection``). ``needs_checksums`` is the missing local ``.dict``
    of a ``reads realign`` --ref whose names and lengths fit its CRAM: the
    worker computes its M5s and may reject it for the library's FASTA."""

    fasta: Path | None
    lengths: dict[str, int]
    dictionary: list[dict[str, str]]
    unconfirmed: Path | None = None
    needs_records: Path | None = None
    needs_checksums: Path | None = None
    build: str | None = None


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


def _local_allowed(path: Path) -> bool:
    return read_scope.may_follow(path) and not is_cloud_offline_path(path)


def _read_indexes(
    reference: Path,
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> tuple[dict[str, int], list[dict[str, str]], Path | None]:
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
    return lengths, dictionary, uninspectable


def _dict_lengths(dictionary: list[dict[str, str]]) -> dict[str, int]:
    return {
        row["SN"]: int(row["LN"])
        for row in dictionary
        if "SN" in row and row.get("LN", "").isdigit()
    }


def read_bounded_metadata(
    reference: Path,
    *,
    allowed: Callable[[Path], bool],
    max_bytes: int = MAX_INDEX_BYTES,
) -> tuple[dict[str, int], list[dict[str, str]], Path | None]:
    """Read bounded ``.fai`` lengths and ``.dict`` rows for ``reference``."""
    lengths, dictionary, uninspectable = _read_indexes(
        reference, allowed=allowed, max_bytes=max_bytes
    )
    if not lengths and dictionary:
        lengths = _dict_lengths(dictionary)
    return lengths, dictionary, uninspectable


def local_metadata(
    reference: Path, *, max_bytes: int = MAX_INDEX_BYTES
) -> tuple[dict[str, int], list[dict[str, str]], Path | None]:
    """``read_bounded_metadata`` within the read scope, treating an online-only
    index as absent rather than downloading it."""
    return read_bounded_metadata(
        reference,
        allowed=_local_allowed,
        max_bytes=max_bytes,
    )


def _explicit_reference(fasta: Path) -> ProbedReference:
    lengths, dictionary, uninspectable = local_metadata(fasta)
    if uninspectable is not None:
        return ProbedReference(None, {}, [], uninspectable)
    return ProbedReference(fasta, lengths, dictionary)


def _decodes(
    fai_lengths: dict[str, int],
    dictionary: list[dict[str, str]],
    header: str,
) -> bool | None:
    """``cram_encoded_with`` on bounded .fai/.dict: the CRAM's @SQ names and
    lengths equal the .fai's, in order, and its M5s, where it records any,
    the .dict's. None when that needs the M5s ``samtools dict`` computes by
    reading the whole FASTA, which has no local .dict."""
    reads = header_sequences(header)
    if not reads:
        return False
    names = [(read.get("SN"), read.get("LN")) for read in reads]
    lengths = [(name, str(length)) for name, length in fai_lengths.items()]
    if lengths and names != lengths:
        return False
    if lengths and not any(read.get("M5") for read in reads):
        return True
    if not dictionary:
        return None
    if names != [(row.get("SN"), row.get("LN")) for row in dictionary]:
        return False
    return all(
        not read.get("M5") or read["M5"].lower() == row.get("M5", "").lower()
        for read, row in zip(reads, dictionary, strict=True)
    )


def realign_library_reference(
    header: str, *, probe: ReferenceProbe = _PROBE
) -> ProbedReference:
    """The FASTA ``reads realign`` falls back to for decoding a CRAM of
    ``header``: ``library_fasta_by_signature``, which searches the built-in
    default library when none is configured."""
    with execution_context.bound(approved_online_only=frozenset()):
        try:
            fasta = library_fasta_by_signature(
                calculate_bam_md5("", header=header), probe=probe
            )
        except ReferenceProbeLimit as limit:
            return ProbedReference(None, {}, [], limit.path)
        except OSError as error:
            unlisted = error.filename or resolve_reference_library()
            return ProbedReference(None, {}, [], Path(unlisted))
    return _explicit_reference(Path(fasta)) if fasta else ProbedReference(None, {}, [])


def resolve_bounded_realign_source(
    input_ref: PathInput | None,
    target: PathInput | None,
    header: str,
    *,
    probe: ReferenceProbe = _PROBE,
) -> ProbedReference:
    """The FASTA ``reads realign`` decodes an input CRAM with
    (``_input_cram_reference``): --input-ref, else --ref when its bounded
    .fai/.dict show it encodes the CRAM (``needs_checksums`` when only its
    M5s can tell), else ``realign_library_reference``."""
    if input_ref is not None:
        explicit = Path(expand_path(input_ref))
        if not read_scope.may_follow(explicit) or not explicit.is_file():
            return ProbedReference(None, {}, [])
        return _explicit_reference(explicit)
    if target is not None:
        candidate = Path(expand_path(target))
        if read_scope.may_follow(candidate) and candidate.is_file():
            fai_lengths, dictionary, uninspectable = _read_indexes(
                candidate, allowed=_local_allowed
            )
            if uninspectable is not None:
                return ProbedReference(None, {}, [], uninspectable)
            encoder = ProbedReference(
                candidate, fai_lengths or _dict_lengths(dictionary), dictionary
            )
            decodes = _decodes(fai_lengths, dictionary, header)
            if decodes is None:
                return encoder._replace(
                    needs_checksums=Path(reference_dict_path(candidate))
                )
            if decodes:
                return encoder
    return realign_library_reference(header, probe=probe)


def resolve_bounded_cram_source(
    specified: PathInput | None, header: str
) -> ProbedReference:
    """``base_args()``'s CRAM source FASTA, confirmed for decoding.

    Selects as ``resolve_reference()`` does, by the shared ``ReferenceLibrary``
    resolver in probe mode, then confirms the FASTA only when its bounded
    ``.fai``/``.dict`` match every input contig in length and M5. A probe
    bound reached first leaves it ``unconfirmed``.
    """
    unconfirmed = ProbedReference(None, {}, [])
    expanded = Path(expand_path(specified)) if specified else None
    if expanded is not None and not read_scope.may_follow(expanded):
        return unconfirmed
    if expanded is not None and expanded.is_file():
        return _explicit_reference(expanded)
    lengths = sequence_lengths(header)
    if not lengths:
        return unconfirmed
    selection = resolve_metadata_reference(
        expanded, md5_sig=calculate_bam_md5("", header=header)
    )
    if selection.fasta is None:
        return unconfirmed._replace(unconfirmed=selection.unconfirmed)
    ref_lengths, dictionary, uninspectable = local_metadata(selection.fasta)
    if uninspectable is not None:
        return unconfirmed._replace(unconfirmed=uninspectable)
    sequences = header_sequences(header)
    try:
        problems = alignment_reference_problems(
            sequences, ref_lengths, dictionary, allow_reference_subset=False
        )
    except (KeyError, ValueError):
        return unconfirmed
    mismatch = (
        problems
        if sequences
        else any(ref_lengths.get(name) != length for name, length in lengths.items())
    )
    if not ref_lengths or mismatch:
        return unconfirmed
    return ProbedReference(selection.fasta, ref_lengths, dictionary)
