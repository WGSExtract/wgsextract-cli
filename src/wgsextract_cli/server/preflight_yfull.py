"""Bounded preflight diagnostics for ``reads/extract with region=ymt`` (YFull preset)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params
from wgsextract_cli.core import dependencies
from wgsextract_cli.core.alignment.read_counts import UNPAIRED_SAMPLE_LIMIT
from wgsextract_cli.core.alignment.sequencing import read_group_platforms
from wgsextract_cli.core.native_support import tool_unsupported_reason
from wgsextract_cli.core.optional_tools import install_environment
from wgsextract_cli.core.ref_library.bounded import (
    ProbedReference,
    YMtReferenceSelection,
    unconfirmed_message,
)
from wgsextract_cli.core.y_contigs import primary_y, select_contigs
from wgsextract_cli.core.yfull_realign import (
    is_t2t_y_mt,
    plan_yfull_realign,
    resolve_yfull_mappers,
)

from .path_guard import PathGuard
from .preflight_analysis_data import Asset
from .reference_probe import t2t_diagnostics
from .repair_hints import repair_hint
from .transport import Diagnostic

_INDEX_BLOCKERS = frozenset({"index_missing", "index_stale", "index_mismatch"})
_REF_BLOCKERS = frozenset({"reference_mismatch", "assembly_mismatch"})


def _source_reference_diagnostic(
    path: Path, kind: str, source: YMtReferenceSelection
) -> Diagnostic | None:
    fasta = source.reference.fasta
    if source.explicit and source.clash is not None and fasta is not None:
        repair = repair_hint("ref/list", path)
        return {
            "code": "reference_mismatch",
            "field": "ref",
            "severity": "error",
            "message": source.clash.detail(fasta, path),
            "path": str(fasta),
            "repair_op": repair["op"],
            "repair": repair,
        }
    if kind == "bam" and (unconfirmed := source.reference.unconfirmed) is not None:
        return {
            "code": "reference_metadata_unavailable"
            if source.explicit
            else "reference_unconfirmed",
            "field": "ref",
            "severity": "error",
            "message": f"{unconfirmed_message(unconfirmed)} against {path.name}.",
            "path": str(unconfirmed),
        }
    return None


def _realign_diagnostics(
    path: Path,
    field: str,
    kind: str,
    header: str,
    contigs: list[str],
    source_ref: Path | None,
    guard: PathGuard,
    existing: list[Diagnostic],
) -> list[Diagnostic]:
    """Check realignment platform, read pairing and selected mapper."""
    cannot_sample = any(
        row["code"] == "alignment_not_coordinate_sorted"
        or row["code"] in _INDEX_BLOCKERS
        for row in existing
    )
    can_decode = kind != "cram" or (
        source_ref is not None
        and not any(row["code"] in _REF_BLOCKERS for row in existing)
    )
    allow_decode = can_decode and guard.allows(path)
    plan = plan_yfull_realign(
        path,
        header,
        contigs=contigs,
        reference=source_ref if allow_decode else None,
        can_sample=not cannot_sample and allow_decode,
    )
    if plan.mixed_platforms:
        return [
            {
                "code": "mixed_platforms",
                "field": field,
                "severity": "error",
                "message": (
                    f"{path.name} mixes reads from several sequencing platforms "
                    f"({', '.join(plan.mixed_platforms)}) in its read groups and "
                    "cannot be automatically realigned to T2T. Split the reads by "
                    "read group and run each platform separately."
                ),
                "path": str(path),
            }
        ]

    rows: list[Diagnostic] = []
    if plan.platform == "ultima":
        from wgsextract_cli.core.dependencies import get_tool_path
        from wgsextract_cli.core.gatk_engines import (
            configured_engine,
            resolve_gatk_tool,
        )

        gatk_tool, _ = resolve_gatk_tool()
        if reason := tool_unsupported_reason(gatk_tool):
            rows.append(
                {
                    "code": "platform_unsupported",
                    "field": field,
                    "severity": "error",
                    "message": reason,
                    "path": str(path),
                }
            )
        elif (
            configured_engine() == "rgatk"
            and get_tool_path("rgatk", fresh=True) is None
        ):
            rows.append(
                {
                    "code": "tool_missing",
                    "field": "tool",
                    "severity": "error",
                    "message": "rgatk is required (gatk_engine = 'rgatk'), but is not installed.",
                    "tool": "rgatk",
                    "path": str(path),
                }
            )

    if plan.platform == "illumina" and plan.unpaired_count:
        example = f" (e.g. {plan.unpaired_example})" if plan.unpaired_example else ""
        rows.append(
            {
                "code": "unpaired_short_reads",
                "field": field,
                "severity": "error",
                "message": (
                    f"{plan.unpaired_count:,} of {plan.sampled_reads:,} sampled "
                    f"Y/MT primary reads in {path.name}{example} are single-end. "
                    "T2T realignment expects paired short reads or a recognized "
                    "long-read/Ultima platform."
                ),
                "path": str(path),
            }
        )
    elif plan.platform == "illumina" and plan.pairing == "inconclusive":
        if plan.sampled_reads:
            detail = (
                f"Read pairing was checked on the first {plan.sampled_reads:,} "
                f"primary Y/MT reads in {path.name}"
            )
        else:
            detail = (
                f"Read pairing could not be checked within the preflight limit "
                f"for {path.name}"
            )
        rows.append(
            {
                "code": "read_pairing_inconclusive",
                "field": field,
                "severity": "warning",
                "message": (
                    f"{detail}; the run re-checks up to {UNPAIRED_SAMPLE_LIMIT:,} "
                    "reads before realignment."
                ),
                "path": str(path),
            }
        )

    mappers = (
        ()
        if not can_decode and not read_group_platforms(header)
        else resolve_yfull_mappers(plan)
    )
    for mapper in mappers:
        if not dependencies.get_tool_path(mapper, fresh=True):
            issue: Diagnostic = {
                "code": "tool_missing",
                "field": "tool",
                "severity": "error",
                "message": (
                    f"{mapper} is not installed. Realigning these reads to "
                    f"T2T CHM13 v2.0 for YFull requires {mapper}."
                ),
                "tool": mapper,
            }
            if environment := install_environment(mapper):
                issue["environment"] = environment
            rows.append(issue)

    return rows


def _escalate_or_append(
    existing: list[Diagnostic],
    rows: list[Diagnostic],
    *,
    code: str,
    message: str,
    path: Path,
) -> None:
    """Upgrade an existing warning diagnostic to error, or append a new error."""
    upgraded = False
    for row in existing:
        if row["code"] == code:
            row["severity"] = "error"
            upgraded = True
    if not upgraded:
        rows.append(
            {
                "code": code,
                "field": "ref",
                "severity": "error",
                "message": message,
                "path": str(path),
            }
        )


def yfull_diagnostics(
    path: Path,
    field: str,
    kind: str,
    header: str,
    lengths: dict[str, int],
    build: str | None,
    params: Params,
    values: Mapping[str, Any],
    guard: PathGuard,
    prerequisites: set[Asset],
    existing: list[Diagnostic],
    source: YMtReferenceSelection,
    cram_source: ProbedReference | None,
) -> list[Diagnostic]:
    """Check YFull / ``reads/extract with region=ymt`` runtime branches before launch."""
    rows: list[Diagnostic] = []
    specified = getattr(params, "ref", None)
    use_t2t = bool(values.get("t2t"))
    realigns = use_t2t and (build != "t2t" or not is_t2t_y_mt(lengths, header))
    associated_scope = realigns or (
        not use_t2t and values.get("y_scope") == "associated"
    )

    source_problem = _source_reference_diagnostic(path, kind, source)
    if source_problem is not None:
        rows.append(source_problem)

    selection = None
    if associated_scope and lengths:
        if primary_y(list(lengths)) is None:
            rows.append(
                {
                    "code": "missing_y_contig",
                    "field": field,
                    "severity": "error",
                    "message": (
                        f"{path.name} names no Y chromosome (chrY, Y or its "
                        "RefSeq/GenBank accession), so Y-associated extraction "
                        "cannot run."
                    ),
                    "path": str(path),
                }
            )
        else:
            selection = select_contigs(header, "associated", mt=True, source=str(path))

    source_ref: Path | None = None
    unconfirmed: Path | None = None
    if cram_source is not None:
        source_ref, ref_lengths = cram_source.fasta, cram_source.lengths
        unconfirmed = cram_source.unconfirmed
        # Execution's y_selection.check_reference() raises when a CRAM's
        # associated Y contig cannot be confirmed in the local FASTA's .fai/.dict.
        if (
            selection is not None
            and source_ref is not None
            and not ref_lengths
            and any(c.included and c.role == "y_associated" for c in selection.choices)
        ):
            _escalate_or_append(
                existing,
                rows,
                code="reference_metadata_unavailable",
                message=(
                    f"The reference {source_ref.name} has no readable .fai or "
                    ".dict to confirm the input's Y-associated contigs."
                ),
                path=source_ref,
            )

    if not realigns:
        return rows

    if kind == "cram" and source_ref is None and source_problem is None:
        # Bounded preflight cannot confirm self-contained CRAM decoding without
        # scanning slices, so a missing source FASTA must block launch.
        message = (
            f"{unconfirmed_message(unconfirmed)} to decode {path.name}."
            if unconfirmed is not None
            else f"No matching local FASTA was confirmed to decode {path.name}."
        )
        _escalate_or_append(
            existing,
            rows,
            code="reference_unconfirmed",
            message=message,
            path=path,
        )

    rows.extend(t2t_diagnostics(path, specified, guard, prerequisites))
    rows.extend(
        _realign_diagnostics(
            path,
            field,
            kind,
            header,
            selection.contigs if selection is not None else [],
            source_ref,
            guard,
            existing,
        )
    )
    return rows
