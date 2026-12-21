"""Shared data models and pair-classification helpers for ``consensus compare``."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .segment_match import SegmentMatchSummary


@dataclass(frozen=True)
class CompareFileSummary:
    """Metadata summary for one input file in a ``consensus compare`` run."""

    filename: str
    kind: str  # "cfasta" or "microarray"
    sample: str
    build: str | None
    reference_code: str | None
    vendor: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.filename,
            "kind": self.kind,
            "sample": self.sample,
            "build": self.build,
            "reference_code": self.reference_code,
            "vendor": self.vendor,
        }


@dataclass(frozen=True)
class CompareMismatch:
    """One discordant site recorded for the mismatches TSV."""

    chrom: str
    pos: int
    rsid: str
    kind: str  # "snv_or_del", "insertion", "microarray_site"
    file1_call: str
    file2_call: str
    category: str


@dataclass(frozen=True)
class CompareContigStats:
    """Concordance statistics for one contig (or the 'all' total row)."""

    name: str
    sites_evaluated: int
    both_called: int
    both_unread: int
    only_file1_called: int
    only_file2_called: int
    exact_matches: int
    partial_matches: int
    mismatches: int
    non_snv_skipped: int
    insertion_matches: int
    insertion_mismatches: int

    @property
    def matching_pct(self) -> float | None:
        return (
            (100.0 * self.exact_matches / self.both_called)
            if self.both_called > 0
            else None
        )

    @property
    def allele_concordance_pct(self) -> float | None:
        if self.both_called <= 0:
            return None
        shared = 2 * self.exact_matches + self.partial_matches
        return 100.0 * shared / (2 * self.both_called)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sites_evaluated": self.sites_evaluated,
            "both_called": self.both_called,
            "both_unread": self.both_unread,
            "only_file1_called": self.only_file1_called,
            "only_file2_called": self.only_file2_called,
            "exact_matches": self.exact_matches,
            "partial_matches": self.partial_matches,
            "mismatches": self.mismatches,
            "non_snv_skipped": self.non_snv_skipped,
            "insertion_matches": self.insertion_matches,
            "insertion_mismatches": self.insertion_mismatches,
            "matching_pct": round(self.matching_pct, 4)
            if self.matching_pct is not None
            else None,
            "allele_concordance_pct": round(self.allele_concordance_pct, 4)
            if self.allele_concordance_pct is not None
            else None,
        }


@dataclass(frozen=True)
class CfastaCompareSummary:
    """Complete result of comparing two cFASTA (``.cfa`` / ``.bfa``) files."""

    mode: str  # "cfasta_vs_cfasta" or "cfasta_vs_microarray"
    file1: CompareFileSummary
    file2: CompareFileSummary
    region: str | None
    build_mismatch: bool
    warnings: tuple[str, ...]
    totals: CompareContigStats
    contigs: tuple[CompareContigStats, ...]
    mismatches: tuple[CompareMismatch, ...]
    mismatches_truncated: bool
    mismatches_file: str | None = None
    segment_match: SegmentMatchSummary | None = None

    def with_mismatches_file(self, filename: str) -> CfastaCompareSummary:
        return replace(self, mismatches_file=filename)

    def with_segments_file(self, filename: str) -> CfastaCompareSummary:
        if self.segment_match is None:
            return self
        return replace(
            self, segment_match=self.segment_match.with_segments_file(filename)
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.mode,
            "file1": self.file1.to_dict(),
            "file2": self.file2.to_dict(),
            "region": self.region,
            "build_mismatch": self.build_mismatch,
            "warnings": list(self.warnings),
            "totals": self.totals.to_dict(),
            "contigs": [c.to_dict() for c in self.contigs],
            "mismatches_recorded": len(self.mismatches),
            "mismatches_truncated": self.mismatches_truncated,
            "mismatches_file": self.mismatches_file,
        }
        if self.segment_match is not None:
            out["segment_match"] = self.segment_match.to_dict()
        return out


class _ContigAcc:
    __slots__ = (
        "name",
        "sites_evaluated",
        "both_called",
        "both_unread",
        "only_file1_called",
        "only_file2_called",
        "exact_matches",
        "partial_matches",
        "mismatches",
        "non_snv_skipped",
        "insertion_matches",
        "insertion_mismatches",
    )

    def __init__(self, name: str) -> None:
        self.name = name
        self.sites_evaluated = 0
        self.both_called = 0
        self.both_unread = 0
        self.only_file1_called = 0
        self.only_file2_called = 0
        self.exact_matches = 0
        self.partial_matches = 0
        self.mismatches = 0
        self.non_snv_skipped = 0
        self.insertion_matches = 0
        self.insertion_mismatches = 0

    def freeze(self) -> CompareContigStats:
        return CompareContigStats(
            name=self.name,
            sites_evaluated=self.sites_evaluated,
            both_called=self.both_called,
            both_unread=self.both_unread,
            only_file1_called=self.only_file1_called,
            only_file2_called=self.only_file2_called,
            exact_matches=self.exact_matches,
            partial_matches=self.partial_matches,
            mismatches=self.mismatches,
            non_snv_skipped=self.non_snv_skipped,
            insertion_matches=self.insertion_matches,
            insertion_mismatches=self.insertion_mismatches,
        )


def _classify_pair(a1: tuple[str, str], a2: tuple[str, str]) -> str:
    """Return ``exact_match``, ``partial_match``, or ``mismatch`` for two allele pairs."""
    s1 = tuple(sorted(a1))
    s2 = tuple(sorted(a2))
    if s1 == s2:
        return "exact_match"
    if s1[0] == s2[0] or s1[0] == s2[1] or s1[1] == s2[0] or s1[1] == s2[1]:
        return "partial_match"
    return "mismatch"


def _sum_contigs(contigs: tuple[CompareContigStats, ...]) -> CompareContigStats:
    return CompareContigStats(
        name="all",
        sites_evaluated=sum(c.sites_evaluated for c in contigs),
        both_called=sum(c.both_called for c in contigs),
        both_unread=sum(c.both_unread for c in contigs),
        only_file1_called=sum(c.only_file1_called for c in contigs),
        only_file2_called=sum(c.only_file2_called for c in contigs),
        exact_matches=sum(c.exact_matches for c in contigs),
        partial_matches=sum(c.partial_matches for c in contigs),
        mismatches=sum(c.mismatches for c in contigs),
        non_snv_skipped=sum(c.non_snv_skipped for c in contigs),
        insertion_matches=sum(c.insertion_matches for c in contigs),
        insertion_mismatches=sum(c.insertion_mismatches for c in contigs),
    )
