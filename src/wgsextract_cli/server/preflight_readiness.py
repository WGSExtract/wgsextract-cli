"""Job-free, bounded checks of local genomic inputs and their sidecars."""

from __future__ import annotations

import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from itertools import islice
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.call_variants import CallAllParams, call_types
from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import (
    HeaderLimit,
    IndexProbeLimit,
    assembly_of,
    header_lengths,
    header_samples,
    index_paths,
    index_state,
    read_header,
)
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.builds import build_from_path
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.paths import (
    file_generation,
    is_cloud_offline,
    is_cloud_offline_path,
    is_reparse_link,
    online_only_message,
)
from wgsextract_cli.core.process_registry import launch_program
from wgsextract_cli.core.raw._io import peek_cfa_header
from wgsextract_cli.core.raw.reader import is_cfasta_path, is_hfasta_path
from wgsextract_cli.core.readiness.data import SUBSET_REFERENCE_COMMANDS
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    header_sequences,
    reference_dict_path,
    resolve_reference_library,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.bounded import ProbedReference, unconfirmed_message
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.ref_library.resolver import resolve_metadata_reference
from wgsextract_cli.core.reference_evidence_records import header_declares_gvcf
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import is_vcf_path, match_chromosome_name
from wgsextract_cli.core.variant_integrity import variant_end_problem
from wgsextract_cli.core.vcf_headers import AssemblyEvidence
from wgsextract_cli.core.vcf_repair import (
    COPY_NAMES_TAKEN,
    COPY_SUFFIXES,
    GZIP_CHECK_DEFERRED,
    SORT_SUFFIXES,
    UNSORTED_VCF,
    compressed_copy_in_use,
    copy_companions,
    copy_conflict_repair,
    gzip_copy_problem,
    probe_vcf_header,
    sort_destination,
    sorted_copy_plan,
    vcf_order_problem,
    verified_compressed_copy,
)

from .index_access import index_access_problem
from .library import file_stamp
from .library_catalog import catalog_readiness, catalog_repair, match_catalog
from .library_variant_facts import VariantVerdicts
from .path_guard import PathGuard
from .preflight_analysis_data import Asset, check_analysis_data
from .preflight_callers import CALLER_OPERATIONS
from .preflight_cfasta import check_cfasta
from .preflight_yfull import yfull_diagnostics
from .reference_probe import (
    local_reference,
    realign_source_reference,
    reference_incompatible,
    y_mt_reference,
)
from .repair_hints import (
    bgzf_hint,
    fasta_index_hint,
    fasta_sidecars,
    index_hint,
    repair_hint,
    sort_hint,
    vcf_sort_hint,
)
from .transport import Diagnostic, RepairHint

_CALLERS = CALLER_OPERATIONS | {"call/all"}
_INDEX_IF_REGION = _CALLERS | {
    "reads/sort",
    "annotate/vep",
}
_ALIGNMENT_INDEX = frozenset(
    {
        "reads/extract",
        "call/impute",
    }
)
_VARIANT_INDEX = frozenset({"annotate/custom", "vcf/merge", "annotate/vep"})
_COORDINATE = (
    _ALIGNMENT_INDEX | _CALLERS | {"reads/index", "microarray/make", "annotate/vep"}
)
_REFERENCE = _CALLERS | {
    "microarray/make",
    "annotate/custom",
    "call/impute",
    "annotate/vep",
}
_SAME_BUILD = frozenset(
    {"vcf/merge", "vcf/trio", "annotate/custom", "consensus/compare", "consensus/phase"}
)
_REFERENCE_FIELDS = frozenset({"ref", "input_ref"})
_MAX_INDEX_BYTES = 8 << 20
_MAX_ARTIFACTS = 12


def diagnostic(
    code: str,
    field: str,
    message: str,
    *,
    severity: Literal["error", "warning"] = "warning",
    path: Path | None = None,
    repair: RepairHint | None = None,
) -> Diagnostic:
    value: Diagnostic = {
        "code": code,
        "field": field,
        "severity": severity,
        "message": message,
    }
    if path is not None:
        value["path"] = str(path)
    if repair is not None:
        value["repair_op"] = repair["op"]
        value["repair"] = repair
    return value


@dataclass
class InputReadiness:
    diagnostics: list[Diagnostic] = dataclass_field(default_factory=list)
    retains_combined_kit: bool | None = None


def check_inputs(
    name: str,
    params: Params,
    values: Mapping[str, Any],
    checked: Mapping[str, list[Path]],
    guard: PathGuard,
    prerequisites: set[Asset],
    variant_verdicts: VariantVerdicts | None = None,
    sorted_vcf_stamps: Mapping[str, object] | None = None,
) -> InputReadiness:
    readiness = InputReadiness()
    result = readiness.diagnostics
    seen: set[Path] = set()
    builds: set[str] = set()
    merge_lengths: dict[str, int] = {}
    with read_scope.limited_to(guard.allows):
        for field, paths in checked.items():
            if field in _REFERENCE_FIELDS:
                continue
            for path in paths:
                if path in seen or not path.is_file():
                    continue
                kind = _kind(path)
                if kind is None:
                    continue
                if (
                    kind == "cfasta"
                    and isinstance(params, MicroarrayMakeParams)
                    and field == "input"
                ):
                    readiness.retains_combined_kit = _cfasta_combined_kit(params, path)
                if len(seen) == _MAX_ARTIFACTS:
                    result.append(
                        diagnostic(
                            "input_checks_limited",
                            field,
                            "Not all files could be checked in one preflight.",
                        )
                    )
                    return readiness
                seen.add(path)
                rows, build, lengths = _check_one(
                    name,
                    field,
                    path,
                    kind,
                    params,
                    values,
                    guard,
                    prerequisites,
                    variant_verdicts,
                    sorted_vcf_stamps,
                    readiness,
                )
                result.extend(rows)
                contig_conflict = name == "vcf/merge" and any(
                    merge_lengths.get(contig, length) != length
                    for contig, length in lengths.items()
                )
                build_conflict = bool(
                    build and name in _SAME_BUILD and builds and build not in builds
                )
                if contig_conflict or build_conflict:
                    result.append(
                        diagnostic(
                            "assembly_mismatch",
                            field,
                            "Input files declare incompatible reference builds or contig lengths.",
                            path=path,
                            severity="warning"
                            if name == "annotate/custom"
                            else "error",
                        )
                    )
                if build and name in _SAME_BUILD:
                    builds.add(build)
                if name == "vcf/merge":
                    merge_lengths.update(lengths)
        if not seen:
            input_field = next(
                (
                    field
                    for field, paths in checked.items()
                    if field not in _REFERENCE_FIELDS and paths
                ),
                None,
            )
            if input_field is not None:
                result.extend(
                    check_analysis_data(
                        name, input_field, params, values, prerequisites, None
                    )
                )
    return readiness


def _cfasta_combined_kit(params: MicroarrayMakeParams, path: Path) -> bool | None:
    from wgsextract_cli.commands.microarray.make import retains_combined_kit
    from wgsextract_cli.core.raw.cfasta_targets import resolve_cfasta_library_args
    from wgsextract_cli.core.raw.reader import is_cfasta_file

    try:
        if not is_cfasta_file(path):
            return None
        probe = ReferenceProbe()
        ref, md5_sig = resolve_cfasta_library_args(params.ref, str(path), probe=probe)
        selection = resolve_metadata_reference(ref, md5_sig=md5_sig, probe=probe)
    except (OSError, ReferenceProbeLimit):
        return None
    fasta = selection.fasta
    if fasta is None or not fasta.is_file() or is_cloud_offline_path(fasta):
        return None
    if any(
        read_scope.may_follow(sidecar) and is_cloud_offline_path(sidecar)
        for sidecar in fasta_sidecars(fasta)
    ):
        return None
    return retains_combined_kit(selection.build, params.formats)


def _kind(path: Path) -> str | None:
    if is_cfasta_path(path):
        return "cfasta"
    if is_hfasta_path(path):
        return "hfasta"
    suffix = path.suffix.casefold()
    if suffix in {".bam", ".cram", ".bcf"}:
        return suffix[1:]
    return (
        "vcf"
        if is_vcf_path(path)
        or path.name.casefold().endswith((".gvcf", ".gvcf.gz", ".gvcf.bgz"))
        else None
    )


def has_relatedness_pair(paths: list[Path], guard: PathGuard) -> bool:
    from wgsextract_cli.commands.ancestry.relate import sketch_sample

    count = 0
    with read_scope.limited_to(guard.allows):
        for path in islice(dict.fromkeys(paths), _MAX_ARTIFACTS):
            if not guard.allows(path):
                continue
            kind = _kind(path)
            if path.suffix.casefold() == ".somalier":
                try:
                    count += bool(sketch_sample(path))
                except WGSExtractError:
                    continue
            elif kind == "cfasta":
                if peek_cfa_header(path) is not None:
                    count += 1
            elif kind:
                header = (
                    read_cram_header(path)
                    if kind == "cram"
                    else read_header(path, kind)
                )
                if not header:
                    continue
                samples = set(header_samples(header, kind))
                if kind in {"bam", "cram"}:
                    count += len(samples) <= 1
                elif not header_declares_gvcf(header):
                    count += len(samples)
            if count >= 2:
                return True
    return False


def _check_one(
    name: str,
    field: str,
    path: Path,
    kind: str,
    params: Params,
    values: Mapping[str, Any],
    guard: PathGuard,
    prerequisites: set[Asset],
    variant_verdicts: VariantVerdicts | None,
    sorted_vcf_stamps: Mapping[str, object] | None,
    readiness: InputReadiness,
) -> tuple[list[Diagnostic], str | None, dict[str, int]]:
    if kind in ("cfasta", "hfasta"):
        return check_cfasta(
            name,
            field,
            path,
            params,
            values,
            guard,
            prerequisites,
            readiness,
            make_diagnostic=diagnostic,
            reference_check=_reference_diagnostics,
        )
    rows: list[Diagnostic] = []
    alignment = kind in {"bam", "cram"}
    y_mt_extract = name == "reads/extract" and values.get("region") == "ymt"
    bam_sequences = y_mt_extract and kind == "bam"
    probe = probe_vcf_header(path) if kind == "vcf" else None
    header_over_budget = False
    if bam_sequences:
        try:
            header = read_header(path, kind, bam_sequences=True, raise_on_limit=True)
        except HeaderLimit:
            header = None
            header_over_budget = True
    else:
        header = (
            probe.text
            if probe
            else read_cram_header(path)
            if kind == "cram"
            else read_header(path, kind)
        )
    # Quickcheck also reads the BAM dictionary. Don't bypass the header budget.
    if alignment and not header_over_budget:
        valid = _quickcheck(path) if guard.allows(path) else None
        if valid is False:
            return (
                [
                    diagnostic(
                        "alignment_quickcheck_failed",
                        field,
                        "Could not read the alignment header or end marker. Check the original file or replace this copy.",
                        path=path,
                        severity="error",
                    )
                ],
                None,
                {},
            )
        if valid is None:
            rows.append(
                diagnostic(
                    "alignment_quickcheck_unavailable",
                    field,
                    "The local samtools quickcheck could not finish.",
                    path=path,
                )
            )
    if alignment:
        if header is None:
            rows.append(
                diagnostic(
                    "alignment_header_unavailable",
                    field,
                    "Alignment metadata could not be inspected.",
                    path=path,
                )
            )
            return rows, None, {}
    elif not header or not (
        header.startswith("##fileformat=VCF") and "\n#CHROM\t" in header
    ):
        return (
            [
                diagnostic(
                    "variant_header_unreadable",
                    field,
                    (probe.problem if probe else None)
                    or "The VCF or BCF header could not be read.",
                    path=path,
                    severity="error",
                )
            ],
            None,
            {},
        )
    elif end_problem := (
        variant_verdicts.check if variant_verdicts else variant_end_problem
    )(path, vcf=kind != "bcf"):
        return (
            [
                diagnostic(
                    end_problem.code,
                    field,
                    end_problem.message,
                    path=path,
                    severity="error",
                )
            ],
            None,
            {},
        )
    if (
        name in {"reads/index", "vcf/index"}
        and not (values.get("verify") and values.get("touch") is False)
        and (blocker := index_access_problem(path, kind, guard))
    ):
        return (
            [
                diagnostic(
                    "index_destination_unavailable",
                    field,
                    blocker,
                    path=path,
                    severity="error",
                )
            ],
            None,
            {},
        )
    elif (
        name == "ancestry/relate" and field == "inputs" and header_declares_gvcf(header)
    ):
        return (
            [
                diagnostic(
                    "relatedness_gvcf_unsupported",
                    field,
                    "Choose a variant VCF or BCF instead of a reference-confidence gVCF.",
                    path=path,
                    severity="error",
                )
            ],
            None,
            {},
        )

    lengths = header_lengths(header)
    if alignment:
        build = assembly_of(lengths)
        if (
            name == "reads/convert"
            and values.get("to") == "bam"
            and lengths
            and alignment_sort_order(header) in {"unsorted", "queryname"}
        ):
            rows.append(
                diagnostic(
                    "alignment_not_coordinate_sorted",
                    field,
                    "Sort mapped reads before converting to an indexed BAM. Unmapped reads can be converted as they are.",
                    path=path,
                    repair=sort_hint(path),
                )
            )
        elif (
            name in _COORDINATE
            and not (name == "reads/extract" and values.get("region") == "unmapped")
        ) or (name == "qc/coverage" and values.get("quick") is True):
            sort = alignment_sort_order(header)
            if not lengths or sort in {"unsorted", "queryname"}:
                rows.append(
                    diagnostic(
                        "alignment_not_coordinate_sorted",
                        field,
                        "This operation needs an alignment in coordinate order.",
                        path=path,
                        severity="error",
                        repair=sort_hint(path) if lengths else None,
                    )
                )
            elif sort != "coordinate":
                rows.append(
                    diagnostic(
                        "alignment_sort_order_unknown",
                        field,
                        "The alignment header does not declare coordinate order.",
                        path=path,
                    )
                )
    else:
        try:
            build = AssemblyEvidence.from_vcf(header, field).build
        except (UsageError, ValueError):
            problem = diagnostic(
                "variant_reference_metadata_invalid",
                field,
                "The header has invalid or conflicting reference metadata.",
                path=path,
                severity="error" if name == "vcf/trio" else "warning",
            )
            if name == "vcf/trio":
                return [problem], None, lengths
            rows.append(problem)
            build = assembly_of(lengths)

    cannot_index = any(row["code"] == "alignment_not_coordinate_sorted" for row in rows)
    if not cannot_index:
        rows.extend(
            _index_diagnostics(
                name,
                field,
                path,
                kind,
                header,
                values,
                guard,
                plain_vcf=bool(probe and probe.plain),
                sorted_vcf_stamps=sorted_vcf_stamps,
            )
        )
    convert_to = values.get("to") if name == "reads/convert" else None
    needs_reference = (name in _REFERENCE or convert_to in {"bam", "cram"}) and (
        alignment or name in {"annotate/custom", "call/impute", "annotate/vep"}
    )
    analysis_reference = (
        name == "microarray/make"
        or (name in {"ancestry/admixture", "lineage/mt"} and alignment)
        or (
            name == "lineage/y"
            and (
                kind == "cram" or (not alignment and not values.get("no_ref_inference"))
            )
        )
    )
    y_mt = (
        y_mt_reference(getattr(params, "ref", None), header, guard, cram=kind == "cram")
        if y_mt_extract and alignment
        else None
    )
    cram_source = (
        y_mt.cram_source(header) if y_mt is not None and kind == "cram" else None
    )
    # The Y/MT diagnostic reports an explicit length clash with the same
    # evidence as the worker. Don't also report a missing CRAM FASTA.
    if (y_mt is None or not (y_mt.explicit and y_mt.clash)) and (
        analysis_reference
        or needs_reference
        or (kind == "cram" and name != "reads/index")
    ):
        reference_rows = _reference_diagnostics(
            name,
            field,
            path,
            kind,
            header,
            lengths,
            build,
            params,
            guard,
            readiness,
            required=analysis_reference,
            selected_reference=cram_source,
        )
        rows.extend(reference_rows)
        # A row naming a FASTA (its build needs the VCF's records) has one.
        if any(
            row["code"] == "reference_unconfirmed" and row.get("path") == str(path)
            for row in reference_rows
        ):
            match = (
                match_catalog(sequence_signature(lengths), header)
                if alignment
                else None
            )
            genome = match.named if match else None
            prerequisites.add(
                Asset(genome.code, genome.urls) if genome else Asset("Reference FASTA")
            )
    if y_mt is not None:
        rows.extend(
            yfull_diagnostics(
                path,
                field,
                kind,
                header,
                lengths,
                build,
                params,
                values,
                guard,
                prerequisites,
                rows,
                y_mt,
                cram_source,
            )
        )
    rows.extend(check_analysis_data(name, field, params, values, prerequisites, build))
    return rows, build, lengths


def alignment_sort_order(header: str) -> str | None:
    return next(
        (
            tag.removeprefix("SO:")
            for line in header.splitlines()
            if line.startswith("@HD\t")
            for tag in line.split("\t")[1:]
            if tag.startswith("SO:")
        ),
        None,
    )


def _quickcheck(path: Path) -> bool | None:
    samtools = get_tool_path("samtools")
    if not samtools or "##idx##" in str(path):
        return None
    try:
        command = [*_tool_command_parts(samtools), "quickcheck", "-u", "--", str(path)]
        probe = launch_program(
            subprocess.run,
            command,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=restricted_hts_env(command, None),
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return probe.returncode == 0


# Matches daemon/internal/library/vcf_sorted_copy.go:sortedVCFCopyTooLargeMessage.
SORTED_COPY_TOO_LARGE = (
    "This file or its sorted copy is larger than 3 MiB. "
    "The sorted copy can't be checked for changes, so it isn't counted as covering this file."
)
_SORTED_COPY_FULL_FINGERPRINT_MAX = 3 << 20


def sorted_copy_size_blocker(source: Path, guard: PathGuard) -> str | None:
    """Explain the full-fingerprint limit without opening either file."""
    sizes = []
    for path in (source, sort_destination(source)):
        if (
            not read_scope.may_follow(path)
            or guard.resolve_allowed(path) != path
            or read_scope.resolve_allowed(path) != path
        ):
            return None
        try:
            info = path.lstat()
        except OSError:
            return None
        if (
            not stat.S_ISREG(info.st_mode)
            or is_reparse_link(info)
            or is_cloud_offline(info)
            or info.st_size <= 0
        ):
            return None
        sizes.append(info.st_size)
    return (
        SORTED_COPY_TOO_LARGE
        if max(sizes) > _SORTED_COPY_FULL_FINGERPRINT_MAX
        else None
    )


def _unsorted_vcf_plan(
    path: Path, guard: PathGuard, *, plain_vcf: bool
) -> tuple[str, RepairHint | None]:
    """Offer a sorted copy only when ``vcf sort --new-copy`` will run (#2888)."""
    if not path.name.lower().endswith(SORT_SUFFIXES) or not guard.allows_in_roots(
        path.parent
    ):
        return UNSORTED_VCF, vcf_sort_hint(path)
    if problem := sorted_copy_plan(path, guard.allows_in_roots):
        if plain_vcf and (
            problem
            == "A sorted file with this name already exists. It won't be replaced."
        ):
            problem = sorted_copy_size_blocker(path, guard) or problem
        return problem, None
    return UNSORTED_VCF, vcf_sort_hint(path, quick=True)


def verified_sorted_copy(
    source: Path, guard: PathGuard, stamps: Mapping[str, object]
) -> Path | None:
    """Accept only the native Library's decision for this exact file generation."""
    copy = sort_destination(source)
    index = next((item for item in copy_companions(copy) if str(item) in stamps), None)
    if index is None or len(stamps) != 3:
        return None
    for path in (source, copy, index):
        expected = stamps.get(str(path))
        if (
            not isinstance(expected, list)
            or len(expected) != 5
            or not all(type(n) is int for n in expected)
        ):
            return None
        if (
            not read_scope.may_follow(path)
            or guard.resolve_allowed(path) != path
            or read_scope.resolve_allowed(path) != path
        ):
            return None
        try:
            info = path.lstat()
        except OSError:
            return None
        if (
            not stat.S_ISREG(info.st_mode)
            or is_reparse_link(info)
            or is_cloud_offline(info)
        ):
            return None
        actual = file_stamp(info)
        if expected[2:] != list(actual[2:]):
            return None
        for recorded, current in zip(expected[:2], actual[:2], strict=True):
            # Older daemons sent uint64 identities as signed int64. That encoding
            # is reversible only for a live 64-bit identity, never a ReFS ID.
            if recorded < 0:
                if not -(1 << 63) <= recorded < 0 or not 0 <= current < (1 << 64):
                    return None
                recorded += 1 << 64
            if recorded != current:
                return None
    return copy


def _index_diagnostics(
    name: str,
    field: str,
    path: Path,
    kind: str,
    header: str,
    values: Mapping[str, Any],
    guard: PathGuard,
    *,
    plain_vcf: bool,
    sorted_vcf_stamps: Mapping[str, object] | None,
) -> list[Diagnostic]:
    if name in {
        "reads/index",
        "reads/unindex",
        "vcf/unindex",
        "vcf/compress",
        "vcf/sort",
    }:
        return []
    alignment = kind in {"bam", "cram"}
    if kind == "vcf":
        try:
            indexable = is_bgzf(str(path))
        except WGSExtractError:
            return []
        if name in {"vcf/index", "vcf/merge"}:
            problem = None if (indexable or plain_vcf) else gzip_copy_problem(path)
            order_problem = (
                vcf_order_problem(path, file_generation(path), compressed=not plain_vcf)
                if problem is None
                else None
            )
            if (
                name == "vcf/index"
                and plain_vcf
                and order_problem in {None, UNSORTED_VCF}
                and sorted_vcf_stamps
                and (copy := verified_sorted_copy(path, guard, sorted_vcf_stamps))
            ):
                return [
                    diagnostic(
                        "variant_not_indexable",
                        field,
                        f"{copy.name} is a sorted, indexed copy of this file. Use that copy instead.",
                        path=path,
                        severity="error",
                    )
                ]
            if (
                plain_vcf
                and order_problem is None
                and (copy := verified_compressed_copy(path, guard.allows))
            ):
                return [
                    diagnostic(
                        "variant_not_indexable",
                        field,
                        compressed_copy_in_use(copy),
                        path=path,
                        severity="error",
                    )
                ]
            if order_problem == UNSORTED_VCF:
                message, repair = _unsorted_vcf_plan(path, guard, plain_vcf=plain_vcf)
                return [
                    diagnostic(
                        "variant_not_indexable",
                        field,
                        message,
                        path=path,
                        severity="error",
                        repair=repair,
                    )
                ]
            if order_problem:
                return [
                    diagnostic(
                        "variant_not_indexable",
                        field,
                        order_problem,
                        path=path,
                        severity="error",
                    )
                ]
            if not indexable:
                message = (
                    problem.message
                    if problem
                    else "Compress this VCF as BGZF before indexing."
                )
                repair = (
                    None
                    if problem and problem != GZIP_CHECK_DEFERRED
                    else bgzf_hint(
                        path, quick=path.name.lower().endswith(COPY_SUFFIXES)
                    )
                )
                if repair and repair["params"].get("new_copy"):
                    if not guard.allows_in_roots(path.parent):
                        repair = bgzf_hint(path)
                    else:
                        blocker, sortable = copy_conflict_repair(
                            path, guard.allows_in_roots
                        )
                        if blocker:
                            if blocker == COPY_NAMES_TAKEN:
                                blocker = (
                                    sorted_copy_size_blocker(path, guard) or blocker
                                )
                            message = blocker
                            repair = (
                                vcf_sort_hint(path, quick=True) if sortable else None
                            )
                return [
                    diagnostic(
                        problem.code if problem else "variant_not_indexable",
                        field,
                        message,
                        path=path,
                        severity="error",
                        repair=repair,
                    )
                ]
        elif not indexable:
            return []
    if name == "vcf/index":
        return []
    needed = alignment and (
        (name == "call/small" and values.get("caller") == "clair3")
        or (name == "qc/coverage" and values.get("quick") is True)
        or name in _ALIGNMENT_INDEX
        and not (name == "reads/extract" and values.get("region") == "unmapped")
        or (
            (
                name in _INDEX_IF_REGION
                or (name == "reads/convert" and values.get("to") in {"bam", "cram"})
            )
            and bool(values.get("region") or values.get("gene"))
        )
    )
    needed |= kind == "bcf" and name == "annotate/vep" and bool(values.get("region"))
    offline_indexes = [
        Path(candidate)
        for candidate in index_paths(path, kind)
        if is_cloud_offline_path(candidate)
    ]
    if offline_indexes:
        return [
            diagnostic(
                "input_online_only",
                field,
                online_only_message(index),
                severity="warning",
                path=index,
            )
            for index in offline_indexes
        ]
    try:
        index = index_state(path, kind, header, max_bytes=_MAX_INDEX_BYTES)
    except IndexProbeLimit:
        return [
            diagnostic(
                "index_check_limited",
                field,
                "The index exceeds the preflight inspection limit.",
                path=path,
            )
        ]
    if index is None or index.state == "ready":
        return []
    if index.state == "missing" and not (needed or name in _VARIANT_INDEX):
        return []
    code = {
        "missing": "index_missing",
        "stale": "index_stale",
        "mismatched": "index_mismatch",
    }[index.state]
    messages = {
        "index_missing": "No usable index was found alongside the file.",
        "index_stale": "The index points at data the input no longer contains.",
        "index_mismatch": "The index could not be read or does not match the input.",
    }
    return [
        diagnostic(
            code,
            field,
            messages[code],
            path=path,
            repair=index_hint(path, kind, guard, index.path),
            severity="error"
            if needed or (alignment and name in _CALLERS)
            else "warning",
        )
    ]


def _reference_diagnostics(
    name: str,
    field: str,
    path: Path,
    kind: str,
    header: str,
    lengths: dict[str, int],
    build: str | None,
    params: Params,
    guard: PathGuard,
    readiness: InputReadiness,
    *,
    required: bool = False,
    selected_reference: ProbedReference | None = None,
) -> list[Diagnostic]:
    alignment = kind in {"bam", "cram"}
    requested = (
        "hg38"
        if name == "call/impute"
        else build_from_path(getattr(params, "vep_assembly", None) or "")
    )
    if build and requested and build != requested:
        return [
            diagnostic(
                "assembly_mismatch",
                field,
                "The input and the requested operation use different builds.",
                path=path,
                severity="warning"
                if name == "annotate/vep" and not alignment
                else "error",
            )
        ]
    rows = []
    convert_to = getattr(params, "to", None) if name == "reads/convert" else None
    if build is None and (name in _REFERENCE or convert_to in {"bam", "cram"}):
        rows.append(
            diagnostic(
                "assembly_unknown",
                field,
                "The input header does not identify a reference build.",
                path=path,
            )
        )

    specified = getattr(params, "input_ref" if name == "reads/realign" else "ref", None)
    if (
        (kind == "bam" and convert_to == "bam")
        or (name == "reads/realign" and kind != "cram")
        or (
            not alignment and name in {"annotate/custom", "annotate/vep", "call/impute"}
        )
    ):
        return rows
    sequences = header_sequences(header) if alignment else []
    mito_only = name == "lineage/mt" and alignment
    reference_subset = required and not alignment
    if selected_reference is not None:
        probed = selected_reference
    elif name == "reads/realign":
        probed = realign_source_reference(
            specified, getattr(params, "ref", None), header, guard
        )
    else:
        probed = local_reference(
            specified,
            path,
            header,
            guard,
            operation=name,
            alignment=alignment,
            cfasta=kind in ("cfasta", "hfasta"),
            search_beside_input=(
                True if (name == "reads/convert" and convert_to == "ubam") else None
            ),
        )
    (
        reference,
        reference_lengths,
        dictionary,
        unconfirmed,
        needs_records,
        needs_checksums,
        reference_dispatch_build,
    ) = probed
    if reference is None:
        if (
            required
            or kind == "cram"
            or name in _CALLERS | {"microarray/make"}
            or convert_to == "cram"
            or (alignment and name == "annotate/vep")
        ):
            if unconfirmed is not None:
                message = (
                    f"{unconfirmed_message(unconfirmed)}; "
                    "no matching local FASTA was confirmed."
                )
            elif kind == "cram":
                message = "No matching local FASTA was confirmed. CRAM may need the FASTA used to encode it."
            else:
                message = "No matching local FASTA was confirmed."
            root = (
                specified
                if specified and specified.is_dir()
                else resolve_reference_library()
            )
            match = (
                match_catalog(sequence_signature(lengths), header)
                if alignment
                else None
            )
            repair = None
            if match:
                code, facts = catalog_readiness(match, str(root), None)
                repair = catalog_repair(path, match, root, guard, code, facts)
            rows.append(
                diagnostic(
                    "reference_unconfirmed",
                    field,
                    message,
                    path=path,
                    repair=repair or repair_hint("ref/list", path),
                    severity="error"
                    if (required or unconfirmed is not None)
                    else "warning",
                )
            )
        return rows
    if needs_records is not None:
        # Still checked below: a FASTA that can't fit the VCF is an error.
        rows.append(
            diagnostic(
                "reference_unconfirmed",
                field,
                f"{unconfirmed_message(needs_records)}, so the job may use "
                f"another FASTA than {reference.name}, which is checked here.",
                path=reference,
            )
        )
    if needs_checksums is not None:
        rows.append(
            diagnostic(
                "reference_unconfirmed",
                field,
                f"{reference.name} has no local {needs_checksums.name}, so "
                f"whether it encodes {path.name} needs the sequence checksums "
                "the job computes by reading it; if they differ, the job "
                "decodes with a reference library FASTA instead.",
                path=reference,
            )
        )
    ref_field = "input_ref" if name == "reads/realign" else "ref"
    if guard.allows(reference) and is_cloud_offline_path(reference):
        rows.append(
            diagnostic(
                "input_online_only",
                ref_field,
                online_only_message(reference),
                severity="warning",
                path=reference,
            )
        )
        compressed = reference.name.lower().endswith((".gz", ".bgz", ".bgzf"))
        candidate_sidecars = (
            Path(f"{reference}.fai"),
            Path(reference_dict_path(reference)),
            *((Path(f"{reference}.gzi"),) if compressed else ()),
        )
        rows.extend(
            diagnostic(
                "input_online_only",
                ref_field,
                online_only_message(item),
                severity="warning",
                path=item,
            )
            for item in candidate_sidecars
            if guard.allows(item) and is_cloud_offline_path(item)
        )
        return rows
    offline_sidecars = [
        item
        for item in fasta_sidecars(reference)
        if guard.allows(item) and is_cloud_offline_path(item)
    ]
    if offline_sidecars:
        rows.extend(
            diagnostic(
                "input_online_only",
                field,
                online_only_message(item),
                severity="warning",
                path=item,
            )
            for item in offline_sidecars
        )
        if not reference_lengths:
            return rows
    if (
        isinstance(params, MicroarrayMakeParams)
        and not offline_sidecars
        and reference.is_file()
    ):
        from wgsextract_cli.commands.microarray.make import retains_combined_kit

        readiness.retains_combined_kit = retains_combined_kit(
            reference_dispatch_build, params.formats
        )
    missing = [
        item.name
        for item in fasta_sidecars(reference)
        if guard.allows(item) and not item.exists()
    ]
    if not reference_lengths or missing:
        rows.append(
            diagnostic(
                "reference_metadata_unavailable",
                field,
                f"The FASTA is missing local sidecars: {', '.join(missing)}."
                if missing
                else "The FASTA's local index or sequence dictionary could not be checked.",
                path=reference,
                repair=fasta_index_hint(reference, guard) if missing else None,
            )
        )
        if not reference_lengths:
            return rows
    if mito_only and (chr_m := match_chromosome_name("MT", lengths)):
        lengths = {chr_m: lengths[chr_m]}
        sequences = [row for row in sequences if row.get("SN") == chr_m]
    subset = (
        mito_only
        or reference_subset
        or name.replace("/", " ") in SUBSET_REFERENCE_COMMANDS
        or (
            isinstance(params, CallAllParams)
            and set(call_types(params.types)) <= {"sv", "cnv"}
        )
    )
    reference_build = assembly_of(reference_lengths)
    if (
        not mito_only
        and reference_build
        and (
            (build and build != reference_build)
            or (requested and requested != reference_build)
        )
    ):
        rows.append(
            diagnostic(
                "assembly_mismatch",
                field,
                "The input or requested assembly does not match the FASTA build.",
                path=path,
                severity="error",
                repair=repair_hint("ref/list", path),
            )
        )
    elif lengths and reference_incompatible(
        sequences,
        lengths,
        reference_lengths,
        dictionary,
        allow_subset=subset,
    ):
        rows.append(
            diagnostic(
                "reference_mismatch",
                field,
                "The selected FASTA does not match the input's contig names, lengths or reported checksums.",
                path=path,
                severity="error",
                repair=repair_hint("ref/list", path),
            )
        )
    return rows
