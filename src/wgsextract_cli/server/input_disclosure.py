"""Disclose online-only inputs and references without preparing a job."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

from wgsextract_cli.api._params import Params, param_fields
from wgsextract_cli.api._ref_genomes import (
    RefDenseSaParams,
    RefIndexParams,
    RefVerifyParams,
)
from wgsextract_cli.api._specs.ref import RefGeneMapParams
from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import (
    index_paths,
    read_header,
)
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.folder_scope import FolderScope, is_network_path
from wgsextract_cli.core.paths import expand_path, is_cloud_offline_path
from wgsextract_cli.core.raw.reader import is_dfasta_file, is_dfasta_path
from wgsextract_cli.core.ref_library.assets import (
    DISCLOSURE_PROBE,
    ReferenceProbeLimit,
    is_fasta_path,
    online_only_fasta_candidates,
    reference_fasta_candidates,
    reference_files,
    reference_genomes_dir,
    resolve_input_reference_fasta,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.bounded import (
    realign_library_reference,
    resolve_bounded_realign_source,
)
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceSelection,
    library_roots,
    reference_search_dirs,
    resolve_metadata_reference,
)
from wgsextract_cli.core.variant_files import calculate_bam_md5, is_vcf_path
from wgsextract_cli.core.vcf_repair import probe_vcf_header

from . import online_only_approval

_OUTPUT_PATH_FIELDS = frozenset({"outdir", "output", "output_r2", "save_answers"})
# Operations whose worker reads no reference FASTA for a VCF input. (annotate vep
# passes its FASTA to VEP, --fasta.)
_NO_VCF_REFERENCE_OPERATIONS = frozenset(
    {"lineage/mt", "lineage/y-private", "annotate/custom", "call/impute"}
)


def _t2t_reference_files(
    specified: Path | None, guard: FolderScope | None
) -> tuple[Path, ...]:
    """The files ``extract y-mt-extract --t2t``'s realignment reads: the T2T
    CHM13 v2.0 FASTA ``find_t2t_reference`` finds (fixed names, no listing)
    with its indexes and aligner indexes."""
    from wgsextract_cli.commands._extract_yfull import find_t2t_reference

    fasta = find_t2t_reference(
        specified, allowed=guard.allows if guard is not None else None
    )
    if fasta is None:
        return ()
    return (*online_only_fasta_candidates(fasta), *reference_files(fasta)[1:])


# Operations that align to their --ref FASTA, reading its aligner indexes.
# (A FASTA they choose from a library isn't disclosed: the worker refuses it
# when online-only, refuse_unapproved_online_only_reference().)
_ALIGNMENT_OPERATIONS = frozenset({"reads/align", "reads/realign"})

# Inputs that can use dFASTA indexes even without a dFASTA suffix.
_DFASTA_INPUT_FIELDS = {
    "microarray": ("input",),
    "raw/compare": ("input", "input2"),
    "raw/info": ("input",),
    "raw/phase": ("input", "mother", "father"),
}


def _disclosed_reference(
    specified: Path | None, md5_sig: str | None, header: str, input_path: Path | None
) -> ReferenceSelection:
    selection = resolve_metadata_reference(
        specified, md5_sig=md5_sig, header=header, input_path=input_path
    )
    if selection.unconfirmed is None:
        return selection
    return resolve_metadata_reference(
        specified,
        md5_sig=md5_sig,
        header=header,
        input_path=input_path,
        probe=DISCLOSURE_PROBE,
    )


def _online_only_reference_files(
    folders: list[str], input_path: Path | None
) -> tuple[tuple[Path, ...], Path | None]:
    """The online-only files of every FASTA the worker may select in
    ``folders`` or by ``input_path``'s manifest, and of their indexes. Else,
    with no files, the folder that can't be listed or the manifest beyond the
    probe's bounds: the worker's FASTA may then be any file."""
    try:
        fastas = [
            *(
                fasta
                for folder in folders
                for fasta in reference_fasta_candidates(folder)
            ),
            resolve_input_reference_fasta(input_path, probe=DISCLOSURE_PROBE),
        ]
    except ReferenceProbeLimit as limit:
        return (), limit.path
    except OSError as error:
        return (), Path(error.filename or folders[0])
    files = (
        path
        for fasta in fastas
        if fasta
        for path in online_only_fasta_candidates(Path(fasta))
    )
    return tuple(path for path in files if is_cloud_offline_path(path)), None


def _reference_folders(
    op_name: str, specified: Path | None, input_path: Path
) -> tuple[list[str], Path | None]:
    """The folders the worker selects its FASTA from, and the input whose
    manifest may name one: ``reads realign`` decodes a CRAM with a FASTA
    from the reference library (``library_fasta_by_signature``)."""
    if op_name == "reads/realign":
        library = resolve_reference_library()
        return [library, reference_genomes_dir(library)], None
    root = library_roots(specified).root
    if root is None:
        return [], None
    return reference_search_dirs(root, input_path), input_path


# Operations whose worker's ReferenceLibrary falls back to the built-in default
# library (resolve_reference_library()) when --ref is not given.
_DEFAULT_LIBRARY_OPERATIONS = frozenset({"vcf/variantqc"})


def _worker_references(
    op_name: str,
    params: Params,
    specified: Path | None,
    header: str,
    input_path: Path,
    *,
    alignment: bool,
) -> list[ReferenceSelection]:
    """Each FASTA the worker may select for ``input_path``, or the bound that
    left it unconfirmed."""
    if op_name == "reads/realign":
        # --ref, disclosed as given, when it encodes the CRAM; else the
        # library's FASTA. --input-ref is a FASTA, or the job fails.
        probed = resolve_bounded_realign_source(
            None, getattr(params, "ref", None), header, probe=DISCLOSURE_PROBE
        )
        selections = [ReferenceSelection(probed.fasta, probed.unconfirmed)]
        if probed.needs_checksums is not None:
            # The worker computes --ref's M5s and may fall back to the library.
            fallback = realign_library_reference(header, probe=DISCLOSURE_PROBE)
            selections.append(ReferenceSelection(fallback.fasta, fallback.unconfirmed))
        return selections
    # The worker's ReferenceLibrary, with and without the input (base_args()
    # passes none); a VCF's worker may pass its signature or none.
    signatures: set[str | None] = {calculate_bam_md5("", header=header)}
    if not alignment:
        signatures.add(None)
    return [
        _disclosed_reference(specified, md5_sig, header, candidate_input)
        for md5_sig in signatures
        for candidate_input in (None, input_path)
    ]


def _has_local_dfasta_header(path: Path) -> bool:
    if is_network_path(str(path)) or not read_scope.may_follow(path):
        return False
    with (
        contextlib.suppress(OSError, OnlineOnlyError),
        online_only.local_reads_only(),
        online_only.reference_read(path),
    ):
        return is_dfasta_file(path)  # Only the bounded first-header probe.
    return False


def _genomic_header(path: Path, kind: str) -> str:
    if kind == "cram":
        return read_cram_header(path) or ""
    if kind == "vcf":
        probe = probe_vcf_header(path)
        return (probe.text or "") if probe else ""
    return read_header(path, kind) or ""


class OnlineOnlyInputs(NamedTuple):
    """A submission's online-only inputs, sidecars and the reference
    files its worker may use, as ``(field, path)`` pairs.
    ``unconfirmed_references`` are the folders or manifests that left a
    worker's reference data unknown and its online-only files unnamed."""

    entries: tuple[tuple[str, Path], ...]
    unconfirmed_references: tuple[Path, ...] = ()
    unconfirmed_annotations: tuple[Path, ...] = ()


def online_only_input_entries(
    op_name: str,
    params: Params,
    values: Mapping[str, Any],
    guard: FolderScope | None,
    *,
    references_only: bool = False,
) -> OnlineOnlyInputs:
    """Find online-only inputs, sidecars, and metadata-resolved references.

    The CLI asks for approval of guarded reads only: reference files and
    dFASTA indexes, not the sample inputs themselves. Local input headers can
    still identify those files.
    """
    skipped: set[str] = set(_OUTPUT_PATH_FIELDS)
    if op_name == "annotate/custom" and values.get("ann_vcf"):
        skipped.add("ref")
    if references_only and isinstance(params, RefGeneMapParams):
        # --ref locates the library. Checksum discovery below handles installs.
        skipped.add("ref")
    if params.VCF_INPUT_OVERRIDES_INPUT:
        if values.get("proband"):
            skipped.update(("input", "vcf_input"))
        elif values.get("vcf_input"):
            skipped.add("input")
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    # Each input whose worker's FASTA a probe bound left unknown, and the bound.
    unconfirmed_inputs: dict[Path, Path] = {}
    # Every one is bound to the approval, not just the first.
    unconfirmed_references: dict[Path, None] = {}
    unconfirmed_annotations: dict[Path, None] = {}
    path_key = (
        execution_context.online_only_key
        if references_only
        else online_only_approval.approval_path_key
    )

    def is_disclosable(candidate: Path) -> bool:
        return read_scope.may_follow(candidate) and is_cloud_offline_path(candidate)

    def record(field_name: str, candidate: Path) -> None:
        if references_only:
            candidate = candidate.absolute()
        key = path_key(candidate)
        if key in seen or not read_scope.may_follow(candidate):
            return
        is_online_only = (
            online_only.cli_reference_is_online_only
            if references_only
            else is_cloud_offline_path
        )
        if is_online_only(candidate):
            seen.add(key)
            found.append((field_name, candidate))

    def record_unconfirmed_annotation(path: Path) -> None:
        path_key(path)
        unconfirmed_annotations.setdefault(path)

    dfasta_fields = _DFASTA_INPUT_FIELDS.get(op_name, ())

    def record_dfasta_indexes(field_name: str, path: Path) -> bool:
        indexes = (Path(f"{path}.fai"), Path(f"{path}.gzi"))
        # CLI admission doesn't record the sample, even if it's online-only.
        source_online_only = (
            is_disclosable(path) if references_only else path_key(path) in seen
        )
        # Only read an unfamiliar input's header if it may add to disclosure.
        identified = is_dfasta_path(path) or (
            not source_online_only
            and any(
                path_key(idx) not in seen and is_disclosable(idx) for idx in indexes
            )
            and _has_local_dfasta_header(path)
        )
        # Can't classify an online-only input by its header at admission.
        if identified or (source_online_only and field_name in dfasta_fields):
            for index in indexes:
                record(field_name, index)
        return identified

    fields = param_fields(type(params))
    field_names = {field.name for field in fields}
    genomic_inputs: list[tuple[Path, str]] = []
    # Online-only inputs, whose headers admission doesn't read.
    online_only_genomic: list[tuple[Path, str]] = []
    scope = (
        read_scope.limited_to(guard.allows)
        if guard is not None
        else contextlib.nullcontext()
    )
    with scope:
        for field in fields:
            if not field.spec.path or field.name in skipped:
                continue
            value = getattr(params, field.name)
            paths = value if isinstance(value, tuple) else (value,)
            for path in paths:
                if not isinstance(path, Path):
                    continue
                if references_only:
                    path = Path(expand_path(path))
                if field.name == "ref" and isinstance(params, RefDenseSaParams):
                    from wgsextract_cli.commands.ref.dense_sa import (
                        reference_read_paths,
                    )

                    for candidate in reference_read_paths(params, path):
                        record(field.name, candidate)
                    continue
                reference_argument = field.name in {"ref", "input_ref"}
                if not references_only or reference_argument:
                    record(field.name, path)
                if (
                    references_only
                    and reference_argument
                    and isinstance(params, RefIndexParams)
                ):
                    # Indexing reads the FASTA and its receipt, not the old indexes.
                    record(field.name, manifest_path(path))
                    continue
                suffix = path.suffix.casefold()
                if suffix in {".bam", ".cram", ".bcf"}:
                    kind = suffix[1:]
                elif is_vcf_path(path) or path.name.casefold().endswith(
                    (".gvcf", ".gvcf.gz", ".gvcf.bgz")
                ):
                    kind = "vcf"
                else:
                    kind = None
                if kind is not None:
                    if not references_only or reference_argument:
                        for idx in index_paths(path, kind):
                            record(field.name, Path(idx))
                    if read_scope.may_follow(path) and path.is_file():
                        (
                            online_only_genomic
                            if is_cloud_offline_path(path)
                            else genomic_inputs
                        ).append((path, kind))
                elif (not references_only or reference_argument) and is_fasta_path(
                    path
                ):
                    sidecars = online_only_fasta_candidates(path)[1:]
                    if field.name == "ref" and op_name in _ALIGNMENT_OPERATIONS:
                        sidecars += reference_files(path)[1:]  # aligner indexes
                    for sidecar in sidecars:
                        record(field.name, sidecar)
                    if field.name in dfasta_fields:
                        record_dfasta_indexes(field.name, path)
                elif (
                    not references_only
                    or field.name in dfasta_fields
                    or is_dfasta_path(path)
                ):
                    if record_dfasta_indexes(field.name, path):
                        continue
                    if not references_only and path.name.casefold().endswith(
                        (".tsv.gz", ".tab.gz", ".txt.gz", ".bed.gz")
                    ):
                        for ext in (".tbi", ".csi"):
                            record(field.name, Path(f"{path}{ext}"))

        if references_only and isinstance(params, RefVerifyParams) and params.ref:
            folder = Path(expand_path(params.ref))
            if read_scope.may_follow(folder) and folder.is_dir():
                selection = _disclosed_reference(folder, "", "", None)
                if selection.fasta is not None:
                    for candidate in online_only_fasta_candidates(selection.fasta):
                        record("ref", candidate)
                if selection.unconfirmed is not None:
                    unconfirmed_references.setdefault(selection.unconfirmed)

        # Plain info still checks its FASTA below, but it does not read
        # analysis resources or the assets handled by checksum discovery.
        if op_name != "info":
            from .analysis_downloads import analysis_reference_files
            from .reference_checksum_paths import reference_checksum_paths

            for _, candidate in analysis_reference_files(params):
                record("ref", candidate)

            with online_only.local_reads_only():
                for field_name, candidate in reference_checksum_paths(
                    params, report_unconfirmed=record_unconfirmed_annotation
                ):
                    record(field_name, candidate)

        ref_field = "input_ref" if op_name == "reads/realign" else "ref"
        if (
            ref_field in field_names
            and ref_field not in skipped
            and (genomic_inputs or online_only_genomic)
        ):
            specified = getattr(params, ref_field, None)
            if references_only and isinstance(specified, Path):
                specified = Path(expand_path(specified))
            if specified is None or (
                isinstance(specified, Path)
                and read_scope.may_follow(specified)
                and specified.is_dir()
            ):
                if specified is None and op_name in _DEFAULT_LIBRARY_OPERATIONS:
                    specified = Path(resolve_reference_library())
                for input_path, kind in (*genomic_inputs, *online_only_genomic):
                    alignment = kind in {"bam", "cram"}
                    if (
                        (kind == "bam" and op_name == "bam/to-bam")
                        or (op_name == "reads/realign" and kind != "cram")
                        or (not alignment and op_name in _NO_VCF_REFERENCE_OPERATIONS)
                    ):
                        continue
                    if (input_path, kind) in online_only_genomic:
                        # Reading its header would download it, so the
                        # worker's FASTA is unknown.
                        unconfirmed_inputs.setdefault(input_path, input_path)
                        continue
                    header = _genomic_header(input_path, kind)
                    if not header:
                        continue
                    for selection in _worker_references(
                        op_name,
                        params,
                        specified,
                        header,
                        input_path,
                        alignment=alignment,
                    ):
                        if selection.fasta is not None:
                            for candidate in online_only_fasta_candidates(
                                selection.fasta
                            ):
                                record(ref_field, candidate)
                        # A VCF's records may swap the guessed FASTA.
                        if (
                            beyond := selection.unconfirmed or selection.needs_records
                        ) is not None:
                            unconfirmed_inputs.setdefault(input_path, beyond)
                # The worker's FASTA is unknown: name every one it may use.
                for input_path in unconfirmed_inputs:
                    files, unlisted = _online_only_reference_files(
                        *_reference_folders(op_name, specified, input_path)
                    )
                    for candidate in files:
                        record(ref_field, candidate)
                    if unlisted is not None:
                        unconfirmed_references.setdefault(unlisted)
        if op_name == "extract/y-mt-extract" and getattr(params, "t2t", False):
            # An input already on T2T is only extracted; any other, or one
            # whose header isn't read here, is realigned to T2T CHM13 v2.0.
            if not genomic_inputs or not all(
                build_from_chr1_length(sequence_lengths(_genomic_header(*item)))
                == "t2t"
                for item in genomic_inputs
            ):
                for candidate in _t2t_reference_files(
                    getattr(params, "ref", None), guard
                ):
                    record("ref", candidate)
    return OnlineOnlyInputs(
        tuple(found),
        tuple(unconfirmed_annotations | unconfirmed_references),
        tuple(unconfirmed_annotations),
    )


def online_only_input_paths(
    op_name: str,
    params: Params,
    values: Mapping[str, Any],
    guard: FolderScope | None,
) -> tuple[Path, ...]:
    """Return online-only input files or companion sidecars for a submission."""
    return tuple(
        path
        for _, path in online_only_input_entries(op_name, params, values, guard).entries
    )
