"""``--ref`` given as a reference genome ID (#2859): the catalog code that
``ref get`` installs, such as ``hs37d5``, names that genome's FASTA in the
library ``ref list`` shows. A value that is neither a path nor an installed,
indexed genome ID is an error, so a run never goes ahead without the
reference the user chose."""

import os
import struct
from pathlib import Path
from typing import Any

from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.utils import UsageError

UNKNOWN_SIGNATURE = "0" * 32


def chosen_reference(ref: str) -> tuple[str, str | None]:
    """The FASTA or library folder an explicit ``--ref`` names, and the genome
    ID it was given as (None for a path)."""
    from wgsextract_cli.core.ref_library.catalog import (
        genome_id_fasta,
        get_genome_status,
    )

    if Path(expand_path(ref)).exists():
        return ref, None
    named = genome_id_fasta(ref)
    if named is None:
        raise UsageError(
            f"--ref {ref} is not a FASTA file, a reference library folder or a "
            "reference genome ID. List the genome IDs with 'wgsextract ref list'."
        )
    genome, library, fasta = named
    code = genome["code"]
    # The index check `ref list` uses.
    status = get_genome_status(genome["final"], library, require_gzi=True)
    if status == "unindexed":
        raise CodedError(
            "reference_missing",
            f"--ref {ref}: the {code} reference genome is installed but not "
            f"indexed. Index it with 'wgsextract ref index --ref {fasta}'.",
        )
    if status != "installed":
        raise CodedError(
            "reference_missing",
            f"--ref {ref}: the {code} reference genome is not installed. "
            f"Install it with 'wgsextract ref get {code}'.",
        )
    return str(fasta), code


def _header_variant(header: str, fasta: str) -> dict[str, Any] | None:
    """The catalog genome the header's chrY M5 or reference names pick from
    the masked and unmasked CHM13 v2.0, which share a signature, when
    ``fasta`` is the other one."""
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes
    from wgsextract_cli.core.ref_library.models import (
        _chm13_v2_variant_for_name,
        _disambiguate_chm13_v2,
    )

    chosen = _chm13_v2_variant_for_name(Path(fasta).name)
    if chosen is None:
        return None
    code, final = _disambiguate_chm13_v2(header, None)
    if not final or final == chosen[1]:
        return None
    return next((g for g in get_available_genomes() if g["code"] == code), None)


def _signature_genome(header: str, signature: str) -> dict[str, Any] | None:
    """The catalog genome whose signature is ``signature``; of the masked and
    unmasked CHM13 v2.0, which share one, the one the header's chrY M5 or
    reference names pick, else none. Unlike ``catalog_genome_for``, never one
    a contig count suggests, which this check would refuse."""
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes
    from wgsextract_cli.core.ref_library.models import _disambiguate_chm13_v2

    genomes = [g for g in get_available_genomes() if g["md5"] == signature]
    if len({g["final"] for g in genomes}) > 1:
        _code, final = _disambiguate_chm13_v2(header, None)
        genomes = [g for g in genomes if g["final"] == final]
    return genomes[0] if genomes else None


def _bgzf_index_is_valid(gzi: Path) -> bool:
    """Whether ``gzi`` has the structure samtools writes: a little-endian
    entry count, then 16 bytes per entry."""
    from wgsextract_cli.core.online_only import reference_read

    try:
        with reference_read(gzi), gzi.open("rb") as handle:
            header = handle.read(8)
            size = os.fstat(handle.fileno()).st_size
    except OSError:
        return False
    return len(header) == 8 and size == 8 + 16 * struct.unpack("<Q", header)[0]


def check_genome_matches(
    genome_id: str, fasta: str, signature: str | None, header: str, input_name: str
) -> None:
    """Refuse a genome ID whose sequences aren't the ones ``input_name`` was
    aligned to, naming the genome it was aligned to when the catalog has it.
    The FASTA's indexes go through the resolver's verification first, so an
    online-only index asks for approval instead of reading as a mismatch,
    and an unreadable .fai is a missing reference whatever the input."""
    from wgsextract_cli.core.ref_library.assets import fasta_signature
    from wgsextract_cli.core.ref_library.resolver import verify_reference_fasta

    verify_reference_fasta(Path(fasta))
    fasta_sig = fasta_signature(fasta)
    if fasta_sig is None:
        raise CodedError(
            "reference_missing",
            f"--ref {genome_id}: the index {fasta}.fai is empty or can't be "
            f"read. Index it again with 'wgsextract ref index --ref {fasta}'.",
        )
    # The BGZF index `ref list` requires, checked before cached metrics are used.
    if Path(fasta).suffix.lower() in {".gz", ".bgz"} and not _bgzf_index_is_valid(
        Path(f"{fasta}.gzi")
    ):
        raise CodedError(
            "reference_missing",
            f"--ref {genome_id}: the BGZF index {fasta}.gzi is empty or damaged. "
            f"Index it again with 'wgsextract ref index --ref {fasta}'.",
        )
    if not signature or signature == UNKNOWN_SIGNATURE:
        return
    # An MD5 embedded in @CO or @RG keeps its case; FASTA signatures are lower.
    signature = signature.lower()
    if fasta_sig == signature:
        aligned_to = _header_variant(header, fasta)
        if aligned_to is None:
            return
    else:
        aligned_to = _signature_genome(header, signature)
    if aligned_to is None:
        raise UsageError(
            f"--ref {genome_id} doesn't match {input_name}, which was aligned to "
            "another reference genome. Pass --ref with the FASTA it was aligned to."
        )
    code = aligned_to["code"]
    raise UsageError(
        f"--ref {genome_id} doesn't match {input_name}, which was aligned to "
        f"{code}. Pass --ref {code} (install it with 'wgsextract ref get {code}')."
    )
