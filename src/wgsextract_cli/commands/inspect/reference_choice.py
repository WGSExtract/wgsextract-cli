"""``--ref`` given as a reference genome ID (#2859): the catalog code that
``ref get`` installs, such as ``hs37d5``, names that genome's FASTA in the
library ``ref list`` shows. A value that is neither a path nor an installed,
indexed genome ID is an error, so a run never goes ahead without the
reference the user chose."""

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
        library_named_by,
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
    # The library and index check `ref list` uses.
    configured_fasta = settings.get("reference_fasta")
    library = library_named_by(
        configured_fasta if isinstance(configured_fasta, str) else None
    )
    fasta = Path(reference_genomes_dir(library), final)
    status = get_genome_status(final, library, require_gzi=True)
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


def check_genome_matches(
    genome_id: str, fasta: str, signature: str | None, header: str, input_name: str
) -> None:
    """Refuse a genome ID whose sequences aren't the ones ``input_name`` was
    aligned to, naming the genome it was aligned to when the catalog has it.
    The FASTA's indexes go through the resolver's verification first, so an
    online-only index asks for approval instead of reading as a mismatch."""
    from wgsextract_cli.core.ref_library.assets import fasta_signature
    from wgsextract_cli.core.ref_library.catalog import catalog_genome_for
    from wgsextract_cli.core.ref_library.resolver import verify_reference_fasta

    if not signature or signature == _UNKNOWN_SIGNATURE:
        return
    verify_reference_fasta(Path(fasta))
    fasta_sig = fasta_signature(fasta)
    if fasta_sig is None:
        raise CodedError(
            "reference_missing",
            f"--ref {genome_id}: the index {fasta}.fai is empty or can't be "
            f"read. Index it again with 'wgsextract ref index --ref {fasta}'.",
        )
    # An MD5 embedded in @CO or @RG keeps its case; FASTA signatures are lower.
    signature = signature.lower()
    if fasta_sig == signature:
        aligned_to = _header_variant(header, fasta)
        if aligned_to is None:
            return
    else:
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


def run_info_reference(ref: str | None, md5_sig: str | None, header: str) -> str | None:
    """The FASTA ``inspect`` and ``qc coverage`` read ``header``'s input with:
    ``resolve_reference`` from ``ref`` or the configured reference_library.
    With neither, the default library `ref get` installs into gives only a
    FASTA whose signature matches the input, never a guess, as preflight and
    job admission resolve it (``DEFAULT_LIBRARY_OPERATIONS``), with the
    signature lowercased (``default_library_signature``)."""
    from wgsextract_cli.core.ref_library.resolver import (
        ReferenceLibrary,
        default_library_root,
        default_library_signature,
    )
    from wgsextract_cli.core.variant_files import resolve_reference

    library_root, matching_only = default_library_root(ref)
    md5_sig = default_library_signature(md5_sig)
    if not matching_only:
        return resolve_reference(library_root, md5_sig, header=header)
    return ReferenceLibrary(
        library_root,
        md5_sig,
        skip_full_search=True,
        header=header,
        matching_only=True,
    ).fasta
