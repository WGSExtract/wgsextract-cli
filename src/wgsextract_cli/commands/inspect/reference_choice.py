"""``--ref`` given as a reference genome ID (#2859): the catalog code that
``ref get`` installs, such as ``hs37d5``, names that genome's FASTA in the
reference library. A value that is neither a path nor a genome ID is an
error, so a run never goes ahead without the reference the user chose."""

from pathlib import Path
from typing import Any

from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.utils import UsageError

_UNKNOWN_SIGNATURE = "0" * 32


def _catalog_genome(genome_id: str) -> dict[str, Any] | None:
    """The catalog genome ``genome_id`` names, ignoring case as ``ref get``."""
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes

    wanted = genome_id.upper()
    return next(
        (g for g in get_available_genomes() if g["code"].upper() == wanted), None
    )


def chosen_reference(ref: str) -> tuple[str, str | None]:
    """The FASTA or library folder an explicit ``--ref`` names, and the genome
    ID it was given as (None for a path). An existing path wins over a genome
    ID of the same name."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.ref_library.assets import (
        configured_reference_library,
        reference_genomes_dir,
    )
    from wgsextract_cli.core.ref_library.catalog import get_genome_status

    if Path(expand_path(ref)).exists():
        return ref, None
    genome = _catalog_genome(ref)
    if genome is None:
        raise UsageError(
            f"--ref {ref} is not a FASTA file, a reference library folder or a "
            "reference genome ID. List the genome IDs with 'wgsextract ref list'."
        )
    code, final = genome["code"], genome["final"]
    # The library `ref list` shows and `ref get` installs into.
    library = configured_reference_library(settings)
    if get_genome_status(final, library) != "installed":
        raise CodedError(
            "reference_missing",
            f"--ref {ref}: the {code} reference genome is not installed. "
            f"Install it with 'wgsextract ref get {code}'.",
        )
    return str(Path(reference_genomes_dir(library), final)), code


def check_genome_matches(
    genome_id: str, fasta: str, signature: str | None, header: str, input_name: str
) -> None:
    """Refuse a genome ID whose sequences aren't the ones ``input_name`` was
    aligned to, naming the genome it was aligned to when the catalog has it."""
    from wgsextract_cli.core.ref_library.assets import fasta_signature
    from wgsextract_cli.core.ref_library.catalog import catalog_genome_for

    if not signature or signature == _UNKNOWN_SIGNATURE:
        return
    if fasta_signature(fasta) == signature:
        return
    aligned_to = catalog_genome_for(header, signature)
    if aligned_to is None:
        raise UsageError(
            f"--ref {genome_id} doesn't match {input_name}, which was aligned to "
            "another reference genome. Pass --ref with the FASTA it was aligned to."
        )
    code = aligned_to["code"]
    raise UsageError(
        f"--ref {genome_id} doesn't match {input_name}, which was aligned to "
        f"{code}. Pass --ref {code} (install it with 'wgsextract ref get {code}') "
        "or leave --ref out to find it in the reference library."
    )
