"""Resolve the folders a job uses for write conflict checks."""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from wgsextract_cli.api._params import (
    Params,
    output_directory_inputs,
    param_fields,
    with_config_defaults,
)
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
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.network_options import NETWORK_MODES
from wgsextract_cli.core.network_policy import network_mode
from wgsextract_cli.core.output_location import (
    OUTPUT_FOLDER,
    primary_input,
    writable_directory,
)
from wgsextract_cli.core.paths import expand_path, is_cloud_offline_path
from wgsextract_cli.core.raw._io import resolve_ref_for_dfna
from wgsextract_cli.core.raw.reader import is_dfasta_file, is_dfasta_path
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
    ReferenceSelection,
    library_roots,
    reference_search_dirs,
    resolve_metadata_reference,
)
from wgsextract_cli.core.region_selection import READS_EXTRACT_PRESETS, is_region_file
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import calculate_bam_md5, is_vcf_path
from wgsextract_cli.core.vcf_repair import probe_vcf_header

from . import online_only_approval
from .download_jobs import bind_destination, is_download
from .operations import (
    Operation,
    PathGuard,
    RequestError,
    expand_paths,
    get_operation,
    is_network_path,
    params_from_json,
    resolved_fastq_outputs,
)
from .preflight_sex import sex_diagnostic
from .transport import Diagnostic, JobInputs

DURABLE_BATCH_ANALYSES = ("lineage/mt", "lineage/y", "microarray")

# Guided jobs use private run directories even when Settings chooses the root.
_GUIDED_RUN_PREFIXES = {
    "bam/to-cram": "convert",
    "bam/to-bam": "convert",
    "reads/sort": "convert",
    "bam/unalign": "convert",
    "bam/to-ubam": "convert",
    "reads/subset": "convert",
    "ancestry/admixture": "ancestry",
    "lineage/y": "ancestry",
    "lineage/mt": "ancestry",
    "lineage/y-str": "ancestry",
    "reads/extract": "yfull",
    "consensus/dfasta": "dfasta",
}

# In precedence order: a trio's proband overrides its other inputs.
INPUT_NAMES = ("proband", "vcf_input", "input", "inputs", "r1")
# Main data inputs, not reference assets, output paths, or auxiliary options.
_DISPLAY_INPUTS = {
    *INPUT_NAMES,
    "alignment",
    "directory",
    "father",
    "gvcf",
    "input2",
    "mother",
    "paths",
    "r2",
    "vcf_inputs",
}


def display_inputs(op: str, params: Mapping[str, Any]) -> JobInputs | None:
    operation = get_operation(op)
    if operation is None:
        return None
    paths: dict[str, None] = {}
    sample_selected = False
    for field in operation.fields():
        value = params.get(field.name)
        if field.spec.sample_role == "input_selector" and value:
            sample_selected = True
        if field.name not in _DISPLAY_INPUTS or not field.spec.path:
            continue
        for path in value if isinstance(value, list) else (value,):
            if (
                isinstance(path, str)
                and os.path.isabs(path)
                and not is_network_path(path)
            ):
                paths[os.path.normpath(path)] = None
    if paths:
        return {"paths": list(paths), "sample_selected": sample_selected}
    return None


_OUTPUT_PATH_FIELDS = frozenset({"outdir", "output", "output_r2", "save_answers"})
# Operations whose worker reads no reference FASTA for a VCF input. (annotate vep
# passes its FASTA to VEP, --fasta.)
_NO_VCF_REFERENCE_OPERATIONS = frozenset(
    {"lineage/mt", "lineage/y-private", "annotate/custom", "call/impute"}
)


def _t2t_reference_files(
    specified: Path | None, guard: PathGuard | None
) -> tuple[Path, ...]:
    """The files ``reads extract --region ymt --t2t``'s realignment reads: the T2T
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


_DFASTA_LIBRARY_FIRST_OPERATIONS = frozenset(
    {"ancestry/relate", "extract/region", "lineage/y-private"}
)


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
                op_name == "extract/region"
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
    if op_name != "extract/region":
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


def skips_reference_input(
    op_name: str, params: Params, values: Mapping[str, Any]
) -> bool:
    """Whether ``op_name`` ignores ``ref`` for these parameters."""
    return (
        (op_name == "annotate/custom" and bool(values.get("ann_vcf")))
        or (op_name == "vcf/repair" and getattr(params, "source", None) == "ftdna")
        or (op_name == "qc/vcf" and getattr(params, "engine", None) != "variantqc")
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
    guard: PathGuard | None,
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

    def record_unconfirmed_reference(path: Path) -> None:
        path_key(path)
        unconfirmed_references.setdefault(path)

    def record_unconfirmed_annotation(path: Path) -> None:
        path_key(path)
        unconfirmed_annotations.setdefault(path)

    dfasta_fields = _DFASTA_INPUT_FIELDS.get(op_name, ())
    verify_dfasta_md5 = op_name == "raw/info" and getattr(params, "verify_md5", False)

    def record_dfasta_indexes(field_name: str, path: Path) -> bool:
        indexes = (Path(f"{path}.fai"), Path(f"{path}.gzi"))
        # CLI admission doesn't record the sample, even if it's online-only.
        source_online_only = (
            is_disclosable(path) if references_only else path_key(path) in seen
        )
        # A header can identify a microarray reference dependency even when
        # there are no new online-only indexes to disclose.
        identified = is_dfasta_path(path) or (
            not source_online_only
            and (
                op_name == "microarray"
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
                if op_name == "lineage/mt" and field.name == "ref":
                    from wgsextract_cli.api._specs.lineage import LineageMtParams

                    if (
                        isinstance(params, LineageMtParams)
                        and is_dfasta_path(params.input)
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
                check_dfasta = field.name in dfasta_fields and not (
                    op_name == "microarray" and is_vcf_path(path)
                )
                dfasta = from_dfasta or (
                    (check_dfasta or is_dfasta_path(path))
                    and record_dfasta_indexes(field.name, path)
                )
                needs_dfasta_ref = (
                    field.name == "input"
                    and (
                        from_dfasta
                        or verify_dfasta_md5
                        or (dfasta and op_name == "lineage/y-private")
                        or (
                            dfasta
                            and op_name == "extract/region"
                            and getattr(params, "vcf", False)
                        )
                        or (
                            op_name == "microarray"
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
                if dfasta or (check_dfasta and op_name in {"raw/info", "raw/compare"}):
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
    guard: PathGuard | None,
) -> tuple[Path, ...]:
    """Return online-only input files or companion sidecars for a submission."""
    return tuple(
        path
        for _, path in online_only_input_entries(op_name, params, values, guard).entries
    )


@dataclass(frozen=True)
class Submission:
    values: dict[str, Any]
    params: Params
    outdir: str
    diagnostic: Diagnostic | None
    pinned_outputs: tuple[tuple[str, str], ...] = ()
    online_only: tuple[Path, ...] = ()
    online_only_fields: tuple[tuple[str, Path], ...] = ()
    # Where a worker's FASTA is unknown, so its online-only files can't be
    # disclosed by name: approving runs it anyway.
    unconfirmed_references: tuple[Path, ...] = ()
    unconfirmed_annotations: tuple[Path, ...] = ()

    @property
    def online_only_digest(self) -> str | None:
        """The digest that approves exactly this submission's online-only
        files and unconfirmed reference."""
        if not self.online_only and not self.unconfirmed_references:
            return None
        return online_only_approval.online_only_digest(
            self.online_only, self.unconfirmed_references
        )

    def require_admissible(
        self,
        *,
        allow_online_only: bool = False,
        online_only_digest: str | None = None,
    ) -> frozenset[str]:
        """Refuse an invalid or unapproved submission; return the
        ``approval_keys`` the request approved."""
        self.require_valid()
        return online_only_approval.require_online_only_approval(
            self.online_only,
            self.unconfirmed_references,
            unconfirmed_annotations=self.unconfirmed_annotations,
            allow_online_only=allow_online_only,
            digest=online_only_digest,
        )

    def require_approved(self, approved: frozenset[str]) -> None:
        """Refuse unless ``approved``, the keys a request's digest approved,
        covers this submission's online-only files and unconfirmed reference."""
        self.require_valid()
        keys = online_only_approval.approval_keys(
            self.online_only, self.unconfirmed_references
        )
        if not keys <= approved:
            raise online_only_approval.OnlineOnlyRefused(
                self.online_only,
                self.unconfirmed_references,
                unconfirmed_annotations=self.unconfirmed_annotations,
                changed=bool(approved),
            )

    def require_valid(self) -> None:
        if (issue := self.diagnostic) and issue["severity"] == "error":
            status = (
                403
                if issue["code"] in {"path_not_allowed", "output_not_writable"}
                else 400
            )
            raise RequestError(status, issue["code"], issue["message"])


def _lab_folder_for(
    op: Operation, values: Mapping[str, Any], resolved_root: Path
) -> Path:
    source = primary_input(output_directory_inputs(op.params, values))
    if source is not None:
        return source.parent
    if resolved_root.name == OUTPUT_FOLDER and resolved_root != resolved_root.parent:
        return resolved_root.parent
    return resolved_root


def prepare_submission(
    op: Operation,
    raw: object,
    guard: PathGuard | None,
    *,
    allowed: list[str] | None,
    allowed_files: Iterable[str] = (),
    network: str | None,
    allow_large_download: bool,
    rerun: bool,
    default_outdir: str | None,
    allow_online_only: bool = False,
    guided_job_id: str | None = None,
    batch_job_id: str | None = None,
) -> Submission:
    """Resolve and check the same request for a job or an offline estimate."""
    from .repair_hints import safe_ref_index_destination

    original = params_from_json(op, raw)
    if guard is not None:
        guard.check_request(original)
    values = op.request_values(original)
    if default_outdir and "outdir" in values and not values["outdir"]:
        values["outdir"] = default_outdir
    inferred_lab_default = (
        "outdir" in values
        and not values["outdir"]
        and not settings.get("output_directory")
    )
    filled = with_config_defaults(params_from_json(op, values))
    values = op.request_values(filled)
    resolved_root = Path(values["outdir"]) if values.get("outdir") else None
    job_id = batch_job_id or guided_job_id
    prefix = "batch" if batch_job_id else _GUIDED_RUN_PREFIXES.get(op.name)
    if (
        job_id
        and prefix
        and not getattr(original, "outdir", None)
        and (root := values.get("outdir"))
    ):
        require_uuid4(job_id)
        values["outdir"] = str(Path(root) / f"{prefix}-{job_id}")
    output_issue: Diagnostic | None = None
    if (
        inferred_lab_default
        and resolved_root is not None
        and guard is not None
        and not guard.allows_in_roots(resolved_root)
    ):
        lab_folder = _lab_folder_for(op, values, resolved_root)
        output_issue = {
            "code": "path_not_allowed",
            "field": "outdir",
            "severity": "error",
            "path": str(lab_folder),
            "message": (
                f"The lab folder {lab_folder} isn't in your allowed folders. "
                "Allow this folder or choose an output folder in Settings or for this run."
            ),
        }
    request_params = params_from_json(op, values)
    if guard is not None:
        if output_issue is not None:
            guard.check_explicit_locations(
                params_from_json(op, {**values, "outdir": None})
            )
        else:
            guard.check_explicit_locations(request_params)
    if output_issue is None and resolved_root is not None and guard is not None:
        if inferred_lab_default:
            lab_folder = _lab_folder_for(op, values, resolved_root)
            if (
                resolved_root != lab_folder and resolved_root.is_symlink()
            ) or not writable_directory(resolved_root):
                output_issue = {
                    "code": "output_not_writable",
                    "field": "outdir",
                    "severity": "error",
                    "path": str(lab_folder),
                    "message": (
                        f"The lab folder {lab_folder} isn't writable. "
                        "Choose an output folder in Settings or for this run."
                    ),
                }
        elif not writable_directory(resolved_root):
            output_issue = {
                "code": "output_not_writable",
                "field": "outdir",
                "severity": "error",
                "message": (
                    f"The output folder {resolved_root} isn't writable. "
                    "Choose a writable output folder in Settings or for this run."
                ),
            }
    # Binding installers needs host defaults that request_values intentionally
    # left out of the transport, such as a configured FASTA's library.
    filled = with_config_defaults(request_params)
    bound = bind_destination(filled) if op.kind != "query" else {}
    values.update(bound)
    ceiling = network or network_mode()
    values["network"] = max(
        ceiling, values.get("network") or ceiling, key=NETWORK_MODES.index
    )
    if allow_large_download and not (rerun and is_download(op.name, values)):
        values["allow_large_download"] = True
    values = expand_paths(op, values)
    checked = params_from_json(op, values)
    location_guard = (
        guard
        if guard is not None
        else PathGuard(allowed, files=allowed_files)
        if bound and allowed is not None
        else None
    )
    unallowed_outdir = (
        output_issue is not None and output_issue["code"] == "path_not_allowed"
    )
    checked_for_guard = (
        params_from_json(op, {**values, "outdir": None})
        if unallowed_outdir
        else checked
    )
    if location_guard is not None:
        location_guard.check_explicit_locations(checked_for_guard)
    effective = with_config_defaults(checked)
    pinned_outputs = []
    if location_guard is not None and not unallowed_outdir:
        output_targets: list[tuple[Path, bool]] = [
            (path, False)
            for item in op.fields()
            if item.spec.writes or item.name == "output"
            if isinstance(path := getattr(checked, item.name), Path)
        ]
        output_targets.extend(
            (Path(path), True) for _, path in resolved_fastq_outputs(checked)
        )
        for path, refuse_symlink in output_targets:
            if refuse_symlink and path.is_symlink():
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Output destination is a symbolic link: {path}.",
                )
            try:
                canonical = path.resolve()
            except (OSError, RuntimeError):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Cannot resolve output destination: {path}.",
                ) from None
            if not location_guard.allows_in_roots(canonical):
                raise RequestError(
                    403,
                    "path_not_allowed",
                    f"Output destination is outside the allowed folders: {path}.",
                )
            pinned_outputs.append((str(path), str(canonical)))
    inputs = online_only_input_entries(op.name, effective, values, guard)
    online_only_entries = inputs.entries
    if location_guard is not None and (allow_online_only or not online_only_entries):
        if op.name in {"raw/info", "consensus/to-gvcf"}:
            with read_scope.limited_to(location_guard.allows):
                location_guard.check_implied_locations(checked_for_guard)
        else:
            location_guard.check_implied_locations(checked_for_guard)
    require_output_folder(op, values, default_outdir)
    try:
        if guard is None:
            effective.preflight()
        else:
            with read_scope.limited_to(guard.allows):
                effective.preflight()
    except UsageError as error:
        raise RequestError(400, "usage", str(error)) from None
    issue = output_issue or (
        sex_diagnostic(effective, guard) if guard is not None else None
    )
    if (
        issue is None
        and guard is not None
        and isinstance(effective, RefIndexParams)
        and effective.ref is not None
        and effective.ref.is_file()
        and not is_cloud_offline_path(effective.ref)
        and not safe_ref_index_destination(effective.ref, guard, effective.aligner)
    ):
        issue = {
            "code": "index_destination_unavailable",
            "field": "ref",
            "message": "Reference index files must be writable and must not replace links or nonstandard files.",
            "severity": "error",
            "path": str(effective.ref),
        }
    return Submission(
        values,
        effective,
        output_folder(op, values, default_outdir),
        issue,
        pinned_outputs=tuple(pinned_outputs),
        online_only=tuple(path for _, path in online_only_entries),
        online_only_fields=online_only_entries,
        unconfirmed_references=inputs.unconfirmed_references,
        unconfirmed_annotations=inputs.unconfirmed_annotations,
    )


def unchanged_destination(path: Path, expected: Path) -> bool:
    try:
        return not is_network_path(str(path)) and path.resolve() == expected
    except (OSError, RuntimeError):
        return False


def require_uuid4(job_id: str) -> None:
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        job_id,
    ):
        raise RequestError(400, "invalid_job_id", "Job ID must be a lowercase UUIDv4.")


def _canonical_folder(folder: str) -> str:
    folder = os.path.expanduser(folder)
    # Requests were checked, but never open a network path (see PathGuard).
    if not is_network_path(folder):
        folder = os.path.realpath(folder)
    return folder


def folder_key(folder: str) -> str:
    return os.path.normcase(_canonical_folder(folder))


def folders_overlap(left: Collection[str], right: Collection[str]) -> bool:
    return any(
        a == b
        or (
            a
            and b
            and (
                a.startswith(b.rstrip(os.sep) + os.sep)
                or b.startswith(a.rstrip(os.sep) + os.sep)
            )
        )
        for a in left
        for b in right
    )


def beside_folder(op: Operation, params: Mapping[str, Any]) -> str:
    """The folder an operation writes in beside its ``WRITES_BESIDE`` path:
    the path's own when it is a folder."""
    value = beside_path(op, params)
    return value if is_local_folder(value) else os.path.dirname(value)


def beside_path(op: Operation, params: Mapping[str, Any]) -> str:
    """An operation's ``WRITES_BESIDE`` path: the request's, else the
    configured one."""
    from wgsextract_cli.core.config import settings

    name = op.params.WRITES_BESIDE
    value = params.get(name)
    if not value:
        item = next((f for f in op.fields() if f.name == name), None)
        key = item.spec.config_key if item else None
        value = settings.get(key) if key else None
    return value if isinstance(value, str) else ""


def is_local_folder(value: str) -> bool:
    return (
        bool(value)
        and not is_network_path(value)
        and os.path.isdir(os.path.expanduser(value))
    )


def first_input(params: Mapping[str, Any]) -> str:
    """The input a job's outputs go beside when it names no folder."""
    for name in INPUT_NAMES:
        value = params.get(name)
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, str) and value:
            return value
    return ""


def output_folder(
    op: Operation, params: Mapping[str, Any], default_outdir: str | None
) -> str:
    """Where the operation writes with or without an explicit outdir."""
    folder = params.get("outdir")
    if not folder and op.params.WRITES_BESIDE:
        folder = beside_folder(op, params)
    elif not folder:
        if any(f.name == "outdir" for f in op.fields()):
            folder = default_outdir
        folder = folder or os.path.dirname(first_input(params))
    return _canonical_folder(folder) if folder else ""


def require_output_folder(
    op: Operation, params: Mapping[str, Any], default_outdir: str | None
) -> None:
    names = {f.name for f in op.fields()}
    # With no input to save beside, outputs would go to the working folder.
    if op.params.SAVES_IN_WORKING_FOLDER or op.name == "analyze/comprehensive":
        in_working_folder = not (params.get("outdir") or default_outdir)
    else:
        in_working_folder = (
            not names & set(INPUT_NAMES)
            and not op.params.WRITES_BESIDE
            and not output_folder(op, params, default_outdir)
        )
    if op.kind != "query" and "outdir" in names and in_working_folder:
        raise RequestError(
            400,
            "usage",
            "'outdir' is required: with no configured output folder, this "
            "job would save into the server's working folder.",
        )


def write_folders(
    op: Operation, params: Mapping[str, Any], default_outdir: str | None
) -> frozenset[str]:
    """All folders the operation may write to, including beside its inputs."""
    folders = {os.path.normcase(output_folder(op, params, default_outdir))}
    try:
        typed_params = params_from_json(op, params)
    except RequestError:
        typed_params = None
    if typed_params is not None:
        folders.update(folder_key(os.fspath(f)) for f in typed_params.write_folders())
    if op.params.WRITES_BESIDE and not params.get("outdir"):
        # A library folder given as the FASTA resolves to its genomes folder.
        beside = beside_path(op, params)
        if is_local_folder(beside):
            folders.add(folder_key(reference_genomes_dir(beside)))
    for item in op.fields():
        value = params.get(item.name)
        if not isinstance(value, str) or not value:
            continue
        if item.spec.may_name_file and os.path.dirname(value):
            folders.add(folder_key(os.path.dirname(value)))
        elif (
            item.name in INPUT_NAMES
            and not is_network_path(value)
            and os.path.isdir(value)
        ):
            folders.add(folder_key(value))
    # Omitted outdir isn't a common destination when the operation reports
    # the folders it actually writes (such as an explicit reference library).
    return frozenset(folders - {""} or folders)
