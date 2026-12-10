"""Bounded local FASTA metadata for preflight; never follow header URIs."""

from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from wgsextract_cli.core import execution_context, read_scope, sample_workspace
from wgsextract_cli.core.calling_reference import alignment_reference_problems
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.raw._io import resolve_ref_for_dfna
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    reference_dict_path,
)
from wgsextract_cli.core.ref_library.bounded import (
    IndexStatus,
    ProbedReference,
    local_metadata,
    read_bounded_fai,
    resolve_bounded_cram_source,
    resolve_bounded_realign_source,
)
from wgsextract_cli.core.ref_library.resolver import resolve_metadata_reference
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    is_vcf_path,
    match_chromosome_name,
)

from .operations import PathGuard
from .preflight_analysis_data import Asset
from .repair_hints import fasta_index_hint, fasta_sidecars, reference_download_hint
from .transport import Diagnostic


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


def _guarded(guard: PathGuard | None) -> AbstractContextManager[None]:
    return nullcontext() if guard is None else read_scope.limited_to(guard.allows)


# Operations whose worker passes a VCF input's signature to ReferenceLibrary
# (commands/microarray.py); every worker passes a BAM or CRAM's.
_VCF_SIGNATURE_OPERATIONS = frozenset({"microarray"})
# Operations whose worker selects its FASTA with base_args(), whose
# resolve_reference() passes no input path: nothing beside the input, no build
# from its header or name. (cram_source_reference confirms y-mt-extract's CRAM.)
_BASE_ARGS_OPERATIONS = frozenset(
    {
        "bam/to-bam",
        "bam/to-cram",
        "bam/unalign",
        "reads/sort",
        "reads/subset",
        "reads/unsort",
        *(
            f"extract/{name}"
            for name in (
                "custom",
                "mito-fasta",
                "mito-vcf",
                "mt-bam",
                "region",
                "unmapped",
                "y-mt-extract",
                "ydna-bam",
                "ydna-vcf",
            )
        ),
    }
)


def local_reference(
    specified: Path | None,
    input_path: Path,
    header: str,
    guard: PathGuard | None,
    *,
    operation: str,
    alignment: bool = True,
    dfasta: bool = False,
) -> ProbedReference:
    """The FASTA ``operation``'s worker selects with ``ReferenceLibrary`` for
    ``input_path`` (or ``specified`` itself, as ``resolve_reference()`` falls
    back to), with its bounded local ``.fai`` lengths and ``.dict`` rows,
    whether or not they match the input. Unconfirmed when selecting it or
    reading those indexes reaches a probe bound; ``needs_records`` when it is
    a guess that a buildless VCF's records may swap."""
    signature = alignment or operation in _VCF_SIGNATURE_OPERATIONS
    md5_sig = calculate_bam_md5("", header=header) if signature else None
    with _guarded(guard):
        probe = ReferenceProbe()
        ref_spec = specified
        if dfasta:
            with (
                execution_context.bound(approved_online_only=frozenset()),
                sample_workspace.recording_paused(),
            ):
                try:
                    resolved = resolve_ref_for_dfna(
                        specified, str(input_path), probe=probe
                    )
                except ReferenceProbeLimit as limit:
                    return ProbedReference(None, {}, [], limit.path)
                except OSError:
                    resolved = None
                if resolved:
                    ref_spec = Path(resolved)
        fasta, unconfirmed, needs_records, build = resolve_metadata_reference(
            ref_spec,
            md5_sig=md5_sig,
            header=header,
            input_path=None if operation in _BASE_ARGS_OPERATIONS else input_path,
            probe=probe,
        )
        if unconfirmed is not None:
            return ProbedReference(None, {}, [], unconfirmed)
        if fasta is None and needs_records is not None:
            # The records may name a build whose FASTA the library has.
            return ProbedReference(None, {}, [], needs_records)
        if (
            fasta is None
            and specified is not None
            and read_scope.may_follow(specified)
            and specified.is_file()
        ):
            fasta = specified
        if fasta is None:
            return ProbedReference(None, {}, [])
        lengths, dictionary, beyond = local_metadata(fasta)
    if beyond is not None:
        return ProbedReference(None, {}, [], beyond)
    return ProbedReference(
        fasta, lengths, dictionary, needs_records=needs_records, build=build
    )


def read_bounded_fai_lengths(
    reference: Path, guard: PathGuard
) -> tuple[IndexStatus, dict[str, int]]:
    """Read a FASTA's .fai contig lengths only when allowed, local (an
    online-only one would download) and within 8 MiB."""
    return read_bounded_fai(
        reference,
        allowed=lambda path: guard.allows(path) and not is_cloud_offline_path(path),
    )


def unconfirmed_message(path: Path) -> str:
    """Why preflight could not confirm the worker's FASTA: ``path`` is beyond
    the probe's bounds, or is an input VCF whose build only its records tell."""
    if path.is_dir():
        return f"Reference folder {path.name} has too many files or can't be listed"
    if is_vcf_path(path):
        return (
            f"The header of {path.name} names no build, and finding it needs "
            "the VCF's records"
        )
    if path.name == WORKSPACE_FILE:
        return (
            f"Sample facts file {path.name} is linked, too large or outside the "
            "allowed folders, so the input's build can't be inspected"
        )
    return f"Reference index {path.name} is too large or unreadable to inspect"


def cram_source_reference(
    specified: Path | None, header: str, guard: PathGuard
) -> ProbedReference:
    """``base_args()``'s CRAM source FASTA within ``guard``, confirmed when it
    matches every input contig in length and M5 (a Y/MT-only CRAM may use a
    full GRCh38 FASTA); see ``resolve_bounded_cram_source``."""
    with _guarded(guard):
        return resolve_bounded_cram_source(specified, header)


def realign_source_reference(
    input_ref: Path | None, target: Path | None, header: str, guard: PathGuard
) -> ProbedReference:
    """``reads realign``'s FASTA for decoding a CRAM input within ``guard``;
    see ``resolve_bounded_realign_source``."""
    with _guarded(guard):
        return resolve_bounded_realign_source(input_ref, target, header)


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
    # An online-only FASTA isn't sniffed for BGZF; admission names it.
    sidecars = (
        (
            Path(f"{fasta}.fai"),
            Path(reference_dict_path(fasta)),
            Path(f"{fasta}.gzi"),
        )
        if is_cloud_offline_path(fasta)
        else fasta_sidecars(fasta)
    )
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
