"""Discover online-only input files, sidecars and worker-selected references."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

from wgsextract_cli.api._params import Params, effective_path_kind, param_fields
from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import index_paths, read_header
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.folder_scope import FolderScope, is_network_path
from wgsextract_cli.core.paths import expand_path, is_cloud_offline_path
from wgsextract_cli.core.raw._io import resolve_ref_for_dfna
from wgsextract_cli.core.raw.reader import (
    is_consensus_fasta_path,
    is_dfasta_file,
    is_dfasta_path,
    is_hfasta_file,
)
from wgsextract_cli.core.ref_library.assets import (
    DISCLOSURE_PROBE,
    ReferenceProbe,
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
    DEFAULT_LIBRARY_OPERATIONS,
    ReferenceSelection,
    default_library_root,
    default_library_signature,
    library_roots,
    reference_search_dirs,
    resolve_metadata_reference,
)
from wgsextract_cli.core.region_selection import READS_EXTRACT_PRESETS, is_region_file
from wgsextract_cli.core.variant_files import calculate_bam_md5, is_vcf_path
from wgsextract_cli.core.vcf_repair import probe_vcf_header

from . import online_only_approval

_OUTPUT_PATH_FIELDS = frozenset(
    {"out", "outdir", "output", "output_r2", "save_answers"}
)
# Operations whose worker reads no reference FASTA for a VCF input. (annotate vep
# passes its FASTA to VEP, --fasta.)
_NO_VCF_REFERENCE_OPERATIONS = frozenset(
    {"lineage/mt", "lineage/y-private", "annotate/custom", "call/impute"}
)


def _t2t_reference_files(
    specified: Path | None, guard: FolderScope | None
) -> tuple[Path, ...]:
    """The files ``reads extract --region ymt --t2t``'s realignment reads: the T2T
    CHM13 v2.0 FASTA ``find_t2t_reference`` finds (fixed names, no listing)
    with its indexes and aligner indexes."""
    from wgsextract_cli.core.yfull_realign import find_t2t_reference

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
    "inspect": ("input",),
    "microarray/make": ("input",),
    "consensus/compare": ("input", "input2"),
    "consensus/hfasta": ("input",),
    "consensus/phase": ("input", "mother", "father"),
}


_DFASTA_LIBRARY_FIRST_OPERATIONS = frozenset(
    {"ancestry/relate", "reads/region", "lineage/y-private"}
)


def _disclosed_reference(
    specified: Path | None,
    md5_sig: str | None,
    header: str,
    input_path: Path | None,
    *,
    matching_only: bool = False,
) -> ReferenceSelection:
    selection = resolve_metadata_reference(
        specified,
        md5_sig=md5_sig,
        header=header,
        input_path=input_path,
        matching_only=matching_only,
    )
    if selection.unconfirmed is None:
        return selection
    return resolve_metadata_reference(
        specified,
        md5_sig=md5_sig,
        header=header,
        input_path=input_path,
        probe=DISCLOSURE_PROBE,
        matching_only=matching_only,
    )


def _online_only_reference_files(
    folders: list[str],
    input_path: Path | None,
    *,
    include_gzi: bool = False,
    probe: ReferenceProbe | None = None,
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """List online-only candidates and each folder or manifest we could not probe."""
    fastas: list[str] = []
    unconfirmed: list[Path] = []
    with online_only.local_reads_only():
        for folder in folders:
            try:
                fastas.extend(reference_fasta_candidates(folder, probe=probe))
            except ReferenceProbeLimit as limit:
                unconfirmed.append(limit.path)
            except OSError as error:
                unconfirmed.append(Path(error.filename or folder))
        if input_path is not None:
            try:
                fastas.append(
                    resolve_input_reference_fasta(
                        input_path, probe=probe or DISCLOSURE_PROBE
                    )
                )
            except ReferenceProbeLimit as limit:
                unconfirmed.append(limit.path)
            except OSError as error:
                unconfirmed.append(Path(error.filename or input_path))
    files = (
        path
        for fasta in dict.fromkeys(fastas)
        if fasta
        for path in online_only_fasta_candidates(Path(fasta), include_gzi=include_gzi)
    )
    return tuple(
        path
        for path in files
        if read_scope.may_follow(path) and is_cloud_offline_path(path)
    ), tuple(unconfirmed)


def _reference_folders(
    op_name: str, specified: Path | None, input_path: Path | None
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


def _worker_references(
    op_name: str,
    params: Params,
    specified: Path | None,
    header: str,
    input_path: Path | None,
    *,
    alignment: bool,
    matching_only: bool = False,
) -> list[ReferenceSelection]:
    """Each FASTA the worker may select for the input, or the bound that
    left it unconfirmed; ``input_path`` is None for a worker that searches
    nothing beside its input, and ``matching_only`` for one that takes only
    a FASTA matching the input's signature."""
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
    signature: str | None = calculate_bam_md5("", header=header)
    if alignment and op_name in DEFAULT_LIBRARY_OPERATIONS:
        signature = default_library_signature(signature)
    signatures = {signature}
    if not alignment:
        signatures.add(None)
    return [
        _disclosed_reference(
            specified, md5_sig, header, candidate_input, matching_only=matching_only
        )
        for md5_sig in signatures
        for candidate_input in dict.fromkeys((None, input_path))
    ]


def _dfasta_worker_reference(
    op_name: str, specified: Path | None, input_path: Path
) -> ReferenceSelection:
    with online_only.local_reads_only():
        if not online_only.may_read(input_path) and (
            specified is None or not specified.is_file()
        ):
            return ReferenceSelection(None, input_path)
        if op_name in _DFASTA_LIBRARY_FIRST_OPERATIONS:
            # These workers prefer the library FASTA selected with the input path.
            selection = _disclosed_reference(specified, None, "", input_path)
            if (
                op_name == "reads/region"
                or selection.fasta is not None
                or selection.unconfirmed is not None
            ):
                return selection
        try:
            resolved = resolve_ref_for_dfna(
                specified, str(input_path), probe=DISCLOSURE_PROBE
            )
        except ReferenceProbeLimit as limit:
            return ReferenceSelection(None, limit.path)
        except OnlineOnlyError:
            return ReferenceSelection(None, input_path)
        except OSError as error:
            return ReferenceSelection(
                None, Path(error.filename or specified or input_path)
            )
    return ReferenceSelection(Path(resolved) if resolved else None)


def _dfasta_reference_candidates(
    op_name: str, specified: Path | None, input_path: Path
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    # List every candidate when a metadata bound leaves the worker's reference
    # unknown, without relaxing the byte limit on metadata reads.
    root = library_roots(specified).root
    if root is None:
        return (), ()
    beside_input = input_path if op_name in _DFASTA_LIBRARY_FIRST_OPERATIONS else None
    folders = reference_search_dirs(root, beside_input)
    if op_name != "reads/region":
        folders = list(dict.fromkeys([*folders, str(Path(root, "genomes"))]))
    return _online_only_reference_files(
        folders, beside_input, include_gzi=True, probe=DISCLOSURE_PROBE
    )


def _has_local_dfasta_header(path: Path) -> bool:
    if is_network_path(str(path)) or not read_scope.may_follow(path):
        return False
    with (
        contextlib.suppress(OSError, OnlineOnlyError),
        online_only.local_reads_only(),
        online_only.reference_read(path),
    ):
        return is_dfasta_file(path) or is_hfasta_file(
            path
        )  # Only the bounded first-header probe.
    return False


def _run_info_alignment_kind(path: Path) -> str | None:
    """The kind an ``inspect`` or ``qc coverage`` input without a BAM, CRAM
    or other known suffix has as an alignment: ``bam`` or ``cram`` by its
    first bytes, read only from a local file inside read scope
    (``detect_input_kind``), or ``alignment`` when admission can't read its
    header: a SAM, or an online-only file of unknown kind. None for any
    other input."""
    from wgsextract_cli.core.alignment._index_sidecars import alignment_format
    from wgsextract_cli.core.input_kinds import detect_input_kind, input_kind_by_suffix

    if path.suffix.casefold() in {".bam", ".cram"}:
        return None  # Handled by suffix.
    by_suffix = input_kind_by_suffix(path)
    if by_suffix not in (None, "alignment") or not read_scope.may_follow(path):
        return None
    if is_cloud_offline_path(path):
        return "alignment" if path.is_file() else None
    if detect_input_kind(path) != "alignment":
        return None
    return alignment_format(path) or "alignment"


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


def skips_reference_input(
    op_name: str, params: Params, values: Mapping[str, Any]
) -> bool:
    """Whether ``op_name`` ignores ``ref`` for these parameters."""
    return (
        (op_name == "annotate/custom" and bool(values.get("ann_vcf")))
        or (op_name == "vcf/repair" and getattr(params, "source", None) == "ftdna")
        or (op_name == "qc/vcf" and getattr(params, "engine", None) != "variantqc")
        or (op_name == "ref/get" and bool(getattr(params, "url", None)))
    )


def _custom_region_bed(op_name: str, params: Params) -> tuple[str, Path] | None:
    """Return ``(field, path)`` when ``reads/extract`` selects an actual BED file."""
    if op_name != "reads/extract":
        return None
    literal = getattr(params, "literal_region", None)
    if isinstance(literal, str) and literal:
        field_name, text = "literal_region", literal
    else:
        region = getattr(params, "region", None)
        if not isinstance(region, str) or not region or region in READS_EXTRACT_PRESETS:
            return None
        field_name, text = "region", region
    candidate = Path(text)
    if not read_scope.may_follow(candidate) or not is_region_file(text):
        return None
    return field_name, candidate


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
    if skips_reference_input(op_name, params, values):
        skipped.add("ref")
    if references_only and (
        params.COMMAND in {"data get", "data remove"}
        and getattr(params, "dataset", None) == "gene-map"
    ):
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

    def record_unconfirmed_reference(path: Path) -> None:
        path_key(path)
        unconfirmed_references.setdefault(path)

    def record_unconfirmed_annotation(path: Path) -> None:
        path_key(path)
        unconfirmed_annotations.setdefault(path)

    dfasta_fields = _DFASTA_INPUT_FIELDS.get(op_name, ())
    verify_dfasta_md5 = op_name == "inspect" and getattr(params, "verify_md5", False)

    def record_dfasta_indexes(field_name: str, path: Path) -> bool:
        indexes = (Path(f"{path}.fai"), Path(f"{path}.gzi"))
        # CLI admission doesn't record the sample, even if it's online-only.
        source_online_only = (
            is_disclosable(path) if references_only else path_key(path) in seen
        )
        # A header can identify a microarray reference dependency even when
        # there are no new online-only indexes to disclose.
        identified = is_consensus_fasta_path(path) or (
            not source_online_only
            and (
                op_name in {"microarray/make", "consensus/hfasta"}
                or any(
                    path_key(idx) not in seen and is_disclosable(idx) for idx in indexes
                )
            )
            and _has_local_dfasta_header(path)
        )
        # Can't classify an online-only input by its header at admission.
        if identified or (source_online_only and field_name in dfasta_fields):
            for index in online_only.fasta_index_candidates(path):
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
            if not effective_path_kind(op_name, field, params) or field.name in skipped:
                continue
            value = getattr(params, field.name)
            paths = value if isinstance(value, tuple) else (value,)
            for path in paths:
                if not isinstance(path, Path):
                    continue
                if references_only:
                    path = Path(expand_path(path))
                if (
                    field.name == "ref"
                    and params.COMMAND == "ref index"
                    and getattr(params, "dense_sa", False)
                ):
                    from wgsextract_cli.core.dense_suffix_array import (
                        dense_sa_read_paths,
                    )

                    for candidate in dense_sa_read_paths(
                        path,
                        delete=bool(getattr(params, "delete", False)),
                        list_files=bool(getattr(params, "list_files", False)),
                        interval=int(getattr(params, "interval", None) or 16),
                    ):
                        record(field.name, candidate)
                    continue
                reference_argument = field.name in {"ref", "input_ref"}
                if not references_only or reference_argument:
                    record(field.name, path)
                if (
                    not references_only
                    and op_name == "inspect"
                    and field.name == "input"
                ):
                    from wgsextract_cli.core.fastq_reads import sibling_paths
                    from wgsextract_cli.core.input_kinds import detect_input_kind

                    if detect_input_kind(path) == "fastq":
                        for sibling in sibling_paths(path.expanduser()):
                            record(field.name, sibling)
                        continue
                if (
                    references_only
                    and reference_argument
                    and params.COMMAND == "ref index"
                ):
                    # Indexing reads the FASTA and its receipt, not the old indexes.
                    record(field.name, manifest_path(path))
                    continue
                if op_name == "lineage/mt" and field.name == "ref":
                    mt_input = getattr(params, "input", None)
                    if (
                        params.COMMAND == "lineage mt"
                        and mt_input is not None
                        and is_dfasta_path(mt_input)
                        and not is_fasta_path(path)
                        and read_scope.may_follow(path)
                        and path.is_file()
                    ):
                        # The dFASTA worker uses faidx regardless of the explicit file's name.
                        for index in online_only.fasta_index_candidates(path):
                            record(field.name, index)
                        continue
                from_dfasta = op_name == "consensus/to-gvcf" and field.name == "input"
                # Microarray dispatches VCF/BCF inputs by suffix, before
                # checking for a dFASTA header.
                non_dfasta_suffix = (
                    is_vcf_path(path)
                    or path.suffix.casefold() in {".bam", ".cram", ".sam", ".bcf"}
                    or path.name.casefold().endswith(
                        (
                            ".gvcf",
                            ".gvcf.gz",
                            ".gvcf.bgz",
                            ".fastq",
                            ".fq",
                            ".fastq.gz",
                            ".fq.gz",
                            ".fastq.bgz",
                            ".fq.bgz",
                        )
                    )
                )
                check_dfasta = field.name in dfasta_fields and not (
                    (op_name == "microarray/make" and is_vcf_path(path))
                    or (
                        op_name in {"inspect", "consensus/hfasta"} and non_dfasta_suffix
                    )
                )
                dfasta = from_dfasta or (
                    (check_dfasta or is_consensus_fasta_path(path))
                    and record_dfasta_indexes(field.name, path)
                )
                needs_dfasta_ref = (
                    field.name == "input"
                    and (
                        from_dfasta
                        or verify_dfasta_md5
                        or (dfasta and op_name == "lineage/y-private")
                        or (
                            op_name == "consensus/hfasta"
                            and (
                                dfasta or (check_dfasta and is_cloud_offline_path(path))
                            )
                        )
                        or (
                            dfasta
                            and op_name == "reads/region"
                            and getattr(params, "vcf", False)
                        )
                        or (
                            op_name == "microarray/make"
                            and check_dfasta
                            and (
                                dfasta
                                or (
                                    path.suffix.casefold() not in {".bam", ".cram"}
                                    and is_cloud_offline_path(path)
                                )
                            )
                        )
                    )
                ) or (
                    op_name == "ancestry/relate" and field.name == "inputs" and dfasta
                )
                if (
                    needs_dfasta_ref
                    and not is_network_path(str(path))
                    and read_scope.may_follow(path)
                ):
                    specified = getattr(params, "ref", None)
                    if references_only and isinstance(specified, Path):
                        specified = Path(expand_path(specified))
                    selection = _dfasta_worker_reference(op_name, specified, path)
                    if selection.unconfirmed is not None:
                        unconfirmed_references.setdefault(selection.unconfirmed)
                    if selection.fasta is not None:
                        for candidate in online_only_fasta_candidates(
                            selection.fasta, include_gzi=True
                        ):
                            record("ref", candidate)
                    elif selection.unconfirmed is not None:
                        candidates, unlisted = _dfasta_reference_candidates(
                            op_name, specified, path
                        )
                        for candidate in candidates:
                            record("ref", candidate)
                        for bound in unlisted:
                            unconfirmed_references.setdefault(bound)
                # inspect and qc coverage read an alignment of any name.
                run_info_kind = (
                    _run_info_alignment_kind(path)
                    if not dfasta
                    and field.name == "input"
                    and op_name in DEFAULT_LIBRARY_OPERATIONS
                    else None
                )
                if dfasta or (
                    run_info_kind is None
                    and check_dfasta
                    and op_name in {"inspect", "consensus/compare", "consensus/hfasta"}
                ):
                    continue
                suffix = path.suffix.casefold()
                if run_info_kind is not None:
                    kind = run_info_kind
                elif suffix in {".bam", ".cram", ".bcf"}:
                    kind = suffix[1:]
                elif is_vcf_path(path) or path.name.casefold().endswith(
                    (".gvcf", ".gvcf.gz", ".gvcf.bgz")
                ):
                    kind = "vcf"
                else:
                    kind = None
                if kind is not None:
                    if (
                        not references_only or reference_argument
                    ) and kind != "alignment":
                        for idx in index_paths(path, kind):
                            record(field.name, Path(idx))
                    if read_scope.may_follow(path) and path.is_file():
                        (
                            online_only_genomic
                            if is_cloud_offline_path(path) or kind == "alignment"
                            else genomic_inputs
                        ).append((path, kind))
                elif (not references_only or reference_argument) and is_fasta_path(
                    path
                ):
                    # An explicitly supplied FASTA can be BGZF without a gzip suffix.
                    sidecars = online_only_fasta_candidates(path, include_gzi=True)[1:]
                    if field.name == "ref" and op_name in _ALIGNMENT_OPERATIONS:
                        sidecars += reference_files(path)[1:]  # aligner indexes
                    for sidecar in sidecars:
                        record(field.name, sidecar)
                elif not references_only:
                    if not check_dfasta and record_dfasta_indexes(field.name, path):
                        continue
                    if path.name.casefold().endswith(
                        (".tsv.gz", ".tab.gz", ".txt.gz", ".bed.gz")
                    ):
                        for ext in (".tbi", ".csi"):
                            record(field.name, Path(f"{path}{ext}"))

        if (
            not references_only
            and (region_bed := _custom_region_bed(op_name, params)) is not None
        ):
            record(*region_bed)

        ref_check_path = getattr(params, "ref", None)
        if (
            references_only
            and params.COMMAND == "ref check"
            and not getattr(params, "count_ns", False)
            and ref_check_path
        ):
            folder = Path(expand_path(ref_check_path))
            if read_scope.may_follow(folder) and folder.is_dir():
                selection = _disclosed_reference(folder, "", "", None)
                if selection.fasta is not None:
                    for candidate in online_only_fasta_candidates(selection.fasta):
                        record("ref", candidate)
                if selection.unconfirmed is not None:
                    unconfirmed_references.setdefault(selection.unconfirmed)

        # Plain inspect still checks its FASTA below, but it does not read
        # analysis resources or the assets handled by checksum discovery.
        if op_name != "inspect":
            from .analysis_downloads import analysis_reference_files
            from .reference_checksum_paths import reference_checksum_paths

            for _, candidate in analysis_reference_files(params):
                record("ref", candidate)

            with online_only.local_reads_only():
                for field_name, candidate in reference_checksum_paths(
                    params,
                    report_unconfirmed=record_unconfirmed_reference,
                    report_unconfirmed_annotation=record_unconfirmed_annotation,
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
                if (
                    specified is None
                    and op_name == "qc/vcf"
                    and getattr(params, "engine", None) == "variantqc"
                ):
                    specified = Path(resolve_reference_library())
                # Each input's reference root, and the input whose folder
                # the worker also searches.
                input_roots: dict[Path, tuple[Path | None, Path | None]] = {}
                for input_path, kind in (*genomic_inputs, *online_only_genomic):
                    alignment = kind in {"bam", "cram", "alignment"}
                    root = specified
                    beside: Path | None = input_path
                    matching_only = False
                    if alignment and op_name in DEFAULT_LIBRARY_OPERATIONS:
                        # As run_info_reference: nothing beside the input,
                        # and only a matching FASTA from the default library.
                        library, matching_only = default_library_root(specified)
                        root = Path(library) if library is not None else None
                        beside = None
                    input_roots[input_path] = (root, beside)
                    if (
                        (
                            kind == "bam"
                            and op_name == "reads/convert"
                            and getattr(params, "to", None) == "bam"
                        )
                        or (
                            op_name in {"reads/realign", "library/facts/detect-sex"}
                            and kind != "cram"
                        )
                        or (not alignment and op_name in _NO_VCF_REFERENCE_OPERATIONS)
                    ):
                        continue
                    if (input_path, kind) in online_only_genomic:
                        # Reading its header would download it, or admission
                        # can't read this kind's header (a SAM, or an
                        # online-only file of unknown kind), so the worker's
                        # FASTA is unknown.
                        unconfirmed_inputs.setdefault(input_path, input_path)
                        continue
                    header = _genomic_header(input_path, kind)
                    if not header:
                        continue
                    for selection in _worker_references(
                        op_name,
                        params,
                        root,
                        header,
                        beside,
                        alignment=alignment,
                        matching_only=matching_only,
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
                        *_reference_folders(
                            op_name,
                            *input_roots.get(input_path, (specified, input_path)),
                        )
                    )
                    if unlisted:
                        # Keep marker-only disclosure for the non-dFASTA path.
                        unconfirmed_references.setdefault(unlisted[0])
                    else:
                        for candidate in files:
                            record(ref_field, candidate)
        if op_name == "reads/extract" and getattr(params, "t2t", False):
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
