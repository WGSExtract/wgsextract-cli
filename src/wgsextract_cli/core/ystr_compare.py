"""Compare ``lineage y-str`` calls against a local FamilyTreeDNA Y-STR CSV export."""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core._ystr_ftdna_csv import (
    FtdnaProfile as FtdnaProfile,
)
from wgsextract_cli.core._ystr_ftdna_csv import (
    family_copy_count,
    normalize_allele,
    parse_allele,
)
from wgsextract_cli.core._ystr_ftdna_csv import (
    load_ftdna_csv as load_ftdna_csv,
)
from wgsextract_cli.core.results import CommandResult, human_output
from wgsextract_cli.ydna.ystr.analysis import Call, nist_value
from wgsextract_cli.ydna.ystr.panel import Marker, markers

# Integer repeat-unit differences up to this bound are labelled ``off_by_N``;
# larger integer shifts, microvariant differences and copy-count differences
# are labelled ``mismatch`` (integer shifts still keep their signed ``offset``).
MAX_OFF_BY = 5
# Minimum read agreement fraction for single-copy/sum markers to qualify as a
# consistent offset (when zero spanning reads support the lab allele).
CONSISTENT_OFFSET_MIN_FRACTION = 0.8
CONSISTENT_OFFSET_MIN_SUPPORT = 2


@dataclass(frozen=True)
class MarkerConcordance:
    """Per-marker comparison between a lab Y-STR value and our call."""

    marker: str
    ftdna_order: int | None
    ftdna_panel: str
    lab_value: str | None
    our_value: str | None
    nist_value: str | None
    call_status: str
    spanning_reads: int
    supporting_reads: int
    concordance: str
    offset: int | None
    ftdna_minus_nist: int
    value_verified: bool
    matches_nist: bool
    consistent_offset: bool
    note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConsistentOffsetMarker:
    """Marker whose offset points at a counting-convention difference."""

    marker: str
    offset: int
    lab_value: str
    our_value: str
    nist_value: str
    ftdna_minus_nist: int
    value_verified: bool
    matches_nist: bool
    reason: str
    spanning_reads: int
    supporting_reads: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConcordanceSummary:
    """Headline concordance statistics for a comparison run."""

    lab_panel: str | None
    lab_markers: int
    called_in_lab: int
    matched: int
    off_by: int
    off_by_1: int
    mismatched: int
    not_called: int
    not_in_lab_panel: int
    agreement_called: float | None
    agreement_all_lab: float | None
    consistent_offset_markers: tuple[ConsistentOffsetMarker, ...]
    unrecognized_lab_columns: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["consistent_offset_markers"] = [
            entry.to_dict() for entry in self.consistent_offset_markers
        ]
        data["unrecognized_lab_columns"] = list(self.unrecognized_lab_columns)
        return data


@dataclass(frozen=True)
class ConcordanceReport:
    """Complete per-marker and summary concordance result."""

    source: Path
    rows: tuple[MarkerConcordance, ...]
    summary: ConcordanceSummary

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.name,
            "lab_panel": self.summary.lab_panel,
            "summary": self.summary.to_dict(),
            "markers": [row.to_dict() for row in self.rows],
        }


def _has_consistent_part_support(call: Call) -> bool:
    if not call.alleles:
        return False
    called = normalize_allele(call.value)
    for table in call.alleles:
        part_spanning = sum(table.values())
        if part_spanning <= 0:
            return False
        part_support = sum(
            count
            for allele, count in table.items()
            if normalize_allele(allele) == called
        )
        if (
            part_support < CONSISTENT_OFFSET_MIN_SUPPORT
            or part_support / part_spanning < CONSISTENT_OFFSET_MIN_FRACTION
        ):
            return False
    return True


def _consistent_offset_reason(
    *,
    marker: Marker,
    call: Call,
    lab_value: str,
    offset: int | None,
    matches_nist: bool,
) -> str | None:
    if offset is None or offset == 0:
        return None
    if matches_nist:
        return "nist_convention"
    if call.support < CONSISTENT_OFFSET_MIN_SUPPORT:
        return None
    if not call.alleles:
        return None
    if (
        sum(
            count
            for table in call.alleles
            for allele, count in table.items()
            if normalize_allele(allele) == lab_value
        )
        > 0
    ):
        return None
    if marker.kind != "multicopy" and not _has_consistent_part_support(call):
        return None
    if not marker.value_verified:
        return "unverified_convention"
    return "consistent_reads"


def _build_row(
    marker: Marker,
    call: Call | None,
    *,
    lab_value: str | None,
    our_value: str | None,
    our_nist: str | None,
    concordance: str,
    offset: int | None = None,
    matches_nist: bool = False,
    consistent_offset: bool = False,
    note: str = "",
) -> MarkerConcordance:
    return MarkerConcordance(
        marker=marker.name,
        ftdna_order=marker.ftdna_order,
        ftdna_panel=marker.ftdna_panel,
        lab_value=lab_value,
        our_value=our_value,
        nist_value=our_nist,
        call_status=call.status if call is not None else "not_selected",
        spanning_reads=call.spanning if call is not None else 0,
        supporting_reads=call.support if call is not None else 0,
        concordance=concordance,
        offset=offset,
        ftdna_minus_nist=marker.ftdna_minus_nist,
        value_verified=marker.value_verified,
        matches_nist=matches_nist,
        consistent_offset=consistent_offset,
        note=note,
    )


def _compare_marker(
    marker: Marker,
    call: Call | None,
    profile: FtdnaProfile,
) -> tuple[MarkerConcordance, ConsistentOffsetMarker | None]:
    lab_value = profile.markers.get(marker.name)
    our_value = (
        call.value
        if (call is not None and call.status == "called" and call.value)
        else None
    )
    our_nist = (
        nist_value(call) if (call is not None and our_value is not None) else None
    )

    if lab_value is None:
        return (
            _build_row(
                marker,
                call,
                lab_value=None,
                our_value=our_value,
                our_nist=our_nist,
                concordance="not_in_lab_panel",
            ),
            None,
        )

    if our_value is None or call is None:
        return (
            _build_row(
                marker,
                call,
                lab_value=lab_value,
                our_value=None,
                our_nist=None,
                concordance="not_called",
                note="not in selected --panel" if call is None else "",
            ),
            None,
        )

    if marker.name in profile.multicopy_mismatches:
        expected = family_copy_count(marker)
        observed = len(lab_value.split("-"))
        return (
            _build_row(
                marker,
                call,
                lab_value=lab_value,
                our_value=our_value,
                our_nist=our_nist,
                concordance="mismatch",
                note=(
                    f"copy count mismatch (lab has {observed} copies, "
                    f"panel has {expected})"
                ),
            ),
            None,
        )

    norm_our = normalize_allele(our_value)
    norm_lab = normalize_allele(lab_value)
    if norm_our.lower() == norm_lab.lower():
        return (
            _build_row(
                marker,
                call,
                lab_value=norm_lab,
                our_value=norm_our,
                our_nist=our_nist,
                concordance="match",
                offset=0,
            ),
            None,
        )

    parsed_our, parsed_lab = parse_allele(norm_our), parse_allele(norm_lab)
    offset: int | None = None
    note = ""
    if parsed_our is not None and parsed_lab is not None:
        if parsed_our[1] == parsed_lab[1]:
            offset = parsed_our[0] - parsed_lab[0]
            concordance = (
                f"off_by_{abs(offset)}" if abs(offset) <= MAX_OFF_BY else "mismatch"
            )
        else:
            concordance = "mismatch"
            note = "microvariant difference"
    else:
        concordance = "mismatch"
        if parsed_lab is None:
            note = "unparseable lab allele"

    matches_nist = (
        marker.ftdna_minus_nist != 0
        and our_nist is not None
        and normalize_allele(our_nist) == norm_lab
    )
    reason = _consistent_offset_reason(
        marker=marker,
        call=call,
        lab_value=norm_lab,
        offset=offset,
        matches_nist=matches_nist,
    )
    if matches_nist:
        note = f"matches NIST convention (ftdna_minus_nist={marker.ftdna_minus_nist})"
    elif reason == "unverified_convention":
        note = "unverified FTDNA convention; spanning reads consistently shifted"
    elif reason == "consistent_reads":
        note = "spanning reads consistently shifted from lab value"

    consistent_entry = (
        ConsistentOffsetMarker(
            marker=marker.name,
            offset=offset,
            lab_value=norm_lab,
            our_value=norm_our,
            nist_value=our_nist or norm_our,
            ftdna_minus_nist=marker.ftdna_minus_nist,
            value_verified=marker.value_verified,
            matches_nist=matches_nist,
            reason=reason,
            spanning_reads=call.spanning,
            supporting_reads=call.support,
        )
        if reason is not None and offset is not None
        else None
    )
    return (
        _build_row(
            marker,
            call,
            lab_value=norm_lab,
            our_value=norm_our,
            our_nist=our_nist,
            concordance=concordance,
            offset=offset,
            matches_nist=matches_nist,
            consistent_offset=consistent_entry is not None,
            note=note,
        ),
        consistent_entry,
    )


def compare_calls(calls: Sequence[Call], profile: FtdnaProfile) -> ConcordanceReport:
    """Compare ``lineage y-str`` calls with a parsed FTDNA profile in FTDNA order."""
    calls_by_name = {c.marker.name: c for c in calls}
    ordered_markers = sorted(
        (m for m in markers() if m.name in calls_by_name or m.name in profile.markers),
        key=lambda m: (m.ftdna_order is None, m.ftdna_order or 0, m.name),
    )

    rows: list[MarkerConcordance] = []
    consistent_offsets: list[ConsistentOffsetMarker] = []
    for marker in ordered_markers:
        row, offset_entry = _compare_marker(
            marker, calls_by_name.get(marker.name), profile
        )
        rows.append(row)
        if offset_entry is not None:
            consistent_offsets.append(offset_entry)

    matched = sum(r.concordance == "match" for r in rows)
    off_by = sum(r.concordance.startswith("off_by_") for r in rows)
    off_by_1 = sum(r.concordance == "off_by_1" for r in rows)
    mismatched = sum(r.concordance == "mismatch" for r in rows)
    not_called = sum(r.concordance == "not_called" for r in rows)
    not_in_lab_panel = sum(r.concordance == "not_in_lab_panel" for r in rows)
    called_in_lab = matched + off_by + mismatched
    lab_markers = called_in_lab + not_called

    summary = ConcordanceSummary(
        lab_panel=profile.inferred_panel,
        lab_markers=lab_markers,
        called_in_lab=called_in_lab,
        matched=matched,
        off_by=off_by,
        off_by_1=off_by_1,
        mismatched=mismatched,
        not_called=not_called,
        not_in_lab_panel=not_in_lab_panel,
        agreement_called=round(matched / called_in_lab, 4) if called_in_lab else None,
        agreement_all_lab=round(matched / lab_markers, 4) if lab_markers else None,
        consistent_offset_markers=tuple(consistent_offsets),
        unrecognized_lab_columns=profile.unrecognized_columns,
    )
    return ConcordanceReport(source=profile.source, rows=tuple(rows), summary=summary)


def summarize_consistent_offsets(
    reports: Sequence[ConcordanceReport], *, min_samples: int = 2
) -> dict[str, dict[str, Any]]:
    """Find markers sharing the exact same non-zero integer offset across kits."""
    offsets_by_marker: dict[str, list[int]] = defaultdict(list)
    meta: dict[str, MarkerConcordance] = {}
    for report in reports:
        for row in report.rows:
            if (
                row.lab_value is not None
                and row.our_value is not None
                and row.offset is not None
            ):
                offsets_by_marker[row.marker].append(row.offset)
                meta[row.marker] = row
    found: dict[str, dict[str, Any]] = {}
    for name, offsets in offsets_by_marker.items():
        if len(offsets) < min_samples:
            continue
        mode_offset, mode_n = Counter(offsets).most_common(1)[0]
        if mode_offset != 0 and mode_n == len(offsets):
            row = meta[name]
            found[name] = {
                "offset": mode_offset,
                "samples": len(offsets),
                "value_verified": row.value_verified,
                "ftdna_minus_nist": row.ftdna_minus_nist,
            }
    return found


CONCORDANCE_TSV_HEADER = (
    "marker",
    "ftdna_order",
    "ftdna_panel",
    "lab_value",
    "our_value",
    "nist_value",
    "call_status",
    "spanning_reads",
    "supporting_reads",
    "concordance",
    "offset",
    "ftdna_minus_nist",
    "value_verified",
    "consistent_offset",
    "note",
)


def write_concordance_tsv(report: ConcordanceReport, path: Path) -> None:
    """Write the per-marker concordance table."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(CONCORDANCE_TSV_HEADER)
        for row in report.rows:
            writer.writerow(
                (
                    row.marker,
                    row.ftdna_order if row.ftdna_order is not None else "",
                    row.ftdna_panel,
                    row.lab_value if row.lab_value is not None else "",
                    row.our_value if row.our_value is not None else "",
                    row.nist_value if row.nist_value is not None else "",
                    row.call_status,
                    row.spanning_reads,
                    row.supporting_reads,
                    row.concordance,
                    str(row.offset) if row.offset is not None else "",
                    row.ftdna_minus_nist,
                    "true" if row.value_verified else "false",
                    "true" if row.consistent_offset else "false",
                    row.note,
                )
            )


def write_concordance_json(report: ConcordanceReport, path: Path) -> None:
    """Write the JSON concordance summary and per-marker rows."""
    path.write_text(
        json.dumps(report.to_dict(), indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def concordance_paths(table: Path) -> tuple[Path, Path]:
    """Concordance TSV and JSON paths beside ``<sample>.ystr.tsv``."""
    return (
        table.with_suffix(".concordance.tsv"),
        table.with_suffix(".concordance.json"),
    )


def _format_pct(ratio: float | None) -> str:
    return f"{ratio * 100:.1f}%" if ratio is not None else "n/a"


def record_concordance(
    calls: Sequence[Call],
    profile: FtdnaProfile,
    table: Path,
    *,
    result: CommandResult,
) -> ConcordanceReport:
    """Write concordance files beside ``table``, populate the manifest and print a summary."""
    report = compare_calls(calls, profile)
    tsv_path, json_path = concordance_paths(table)
    write_concordance_tsv(report, tsv_path)
    write_concordance_json(report, json_path)

    s = report.summary
    result.add_input(profile.source, "ystr_compare_csv")
    result.add_output(tsv_path, "ystr_concordance_tsv")
    result.add_output(json_path, "ystr_concordance_json")
    result.add_metrics(
        compare_lab_markers=s.lab_markers,
        compare_called=s.called_in_lab,
        compare_matched=s.matched,
        compare_off_by=s.off_by,
        compare_mismatched=s.mismatched,
        compare_not_called=s.not_called,
        compare_agreement_called=s.agreement_called,
        compare_agreement_all_lab=s.agreement_all_lab,
        compare_consistent_offsets=len(s.consistent_offset_markers),
    )
    details: dict[str, object] = (
        dict(result.details) if isinstance(result.details, Mapping) else {}
    )
    details["comparison"] = report.to_dict()
    result.set_details(details)

    panel_note = f", {s.lab_panel}" if s.lab_panel else ""
    human_output(f"FTDNA comparison ({profile.source.name}{panel_note}):")
    human_output(
        f"  Agreement over called: {s.matched}/{s.called_in_lab} "
        f"({_format_pct(s.agreement_called)}) | "
        f"Over all lab markers: {s.matched}/{s.lab_markers} "
        f"({_format_pct(s.agreement_all_lab)})"
    )
    human_output(
        f"  Breakdown: {s.matched} match, {s.off_by} off_by_N, "
        f"{s.mismatched} mismatch, {s.not_called} not_called, "
        f"{s.not_in_lab_panel} not_in_lab_panel"
    )
    if s.consistent_offset_markers:
        human_output("  Consistent offsets (possible counting-convention difference):")
        for entry in s.consistent_offset_markers:
            sign = f"+{entry.offset}" if entry.offset > 0 else str(entry.offset)
            human_output(
                f"    {entry.marker:<13} lab={entry.lab_value} ours={entry.our_value} "
                f"(offset {sign}, {entry.supporting_reads}/{entry.spanning_reads} reads; "
                f"{entry.reason})"
            )
    human_output(f"Concordance TSV: {tsv_path}\nConcordance JSON: {json_path}\n")
    return report
