"""GEDMatch-style IBD segment matching (centiMorgans), CSV export, and chromosome graphic.

Uses the 8-bit binary consensus FASTA (``.bfa``) IBS classification arrays to scan
chromosome-wide comparisons in vectorized NumPy chunks, identify contiguous
half-identical (IBD1 / HIR) and fully-identical (IBD2 / FIR) matching segments
of at least ``min_cm`` centiMorgans (default ``1.0 cM``), export a downloadable
``.csv`` table, and render a CSP-safe HTML/CSS chromosome comparison graphic.
"""

from __future__ import annotations

import csv
import gzip
import html
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wgsextract_cli.core.builds import canonical_build, major_build_name
from wgsextract_cli.core.chromosomes import autosome_lengths, chromosome_name
from wgsextract_cli.core.par_regions import get_par_regions

from .bfa import IBS_EXACT, IBS_MISMATCH, IBS_PARTIAL

if TYPE_CHECKING:
    import numpy as np

# Standard human sex-averaged genetic lengths (cM) per chromosome (Rutgers/HapMap v3).
_CHROM_GENETIC_CM: dict[str, float] = {
    "1": 286.28,
    "2": 268.84,
    "3": 223.26,
    "4": 214.54,
    "5": 204.09,
    "6": 192.04,
    "7": 187.22,
    "8": 168.00,
    "9": 166.36,
    "10": 181.14,
    "11": 158.22,
    "12": 174.68,
    "13": 125.71,
    "14": 120.20,
    "15": 141.86,
    "16": 134.04,
    "17": 128.49,
    "18": 117.71,
    "19": 107.73,
    "20": 108.27,
    "21": 62.79,
    "22": 74.11,
    "X": 182.00,
}

# Canonical chromosome display order for the GEDMatch-style karyogram.
_KARYOGRAM_ORDER: tuple[str, ...] = (*(str(i) for i in range(1, 23)), "X")
_KARYOGRAM_RANK: dict[str, int] = {c: i for i, c in enumerate(_KARYOGRAM_ORDER)}

# Fallback uniform recombination rate when chromosome is not in _CHROM_GENETIC_CM.
_DEFAULT_CM_PER_MB = 1.2

# Default gap and error thresholds for GEDMatch-style segment detection.
DEFAULT_MIN_CM = 7.0
DEFAULT_MIN_SNPS = 300
DEFAULT_MAX_GAP_BP = 500_000
PREVENT_HARD_BREAKS_MAX_GAP_BP = 25_000_000
DEFAULT_WINDOW_BP = 10_000
_INLINE_SEGMENT_TABLE_LIMIT = 20
# In 30x WGS, IBD1 (half-match) has ~1,000 het differences (IBS1) per Mb (~0.1%),
# whereas IBD2 (full-match) has only rare sequencing errors (<0.01%).
_FULL_MATCH_MAX_PARTIAL_RATE = 0.00025
# On polymorphic microarray markers, IBD2 (full-match) has <1-2% genotyping
# error IBS1 calls, whereas IBD1 (half-match) typically has 25-50% IBS1.
_MARKER_FULL_MATCH_MAX_PARTIAL_RATE = 0.05
# Require at least this many clean matching markers before bridging a single
# isolated IBS0 genotyping error on sparse microarray marker comparisons.
_MARKER_ERROR_BRIDGE_CLEAN_SNPS = 50
_MARKER_STATE_WINDOW_SNPS = 50
_WGS_STATE_WINDOW_BP = 500_000
_LARGE_UNCALLED_GAP_BP = 2_000_000
_HUMAN_SCALE_MIN_POS = 10_000_000

# NCBI36 (Build 36) primary autosome lengths (bp) for sparse-panel cM estimates.
_BUILD36_AUTOSOME_LENGTHS: dict[str, int] = {
    "1": 247_249_719,
    "2": 242_951_149,
    "3": 199_501_827,
    "4": 191_273_063,
    "5": 180_857_866,
    "6": 170_899_992,
    "7": 158_821_424,
    "8": 146_274_826,
    "9": 140_273_252,
    "10": 135_374_737,
    "11": 134_452_384,
    "12": 132_349_534,
    "13": 114_142_980,
    "14": 106_368_585,
    "15": 100_338_915,
    "16": 88_827_254,
    "17": 78_774_742,
    "18": 76_117_153,
    "19": 63_811_651,
    "20": 62_435_964,
    "21": 46_944_323,
    "22": 49_691_432,
}


@dataclass(frozen=True)
class SharedSegment:
    """One contiguous shared DNA segment (IBD1 half-match or IBD2 full-match)."""

    chrom: str
    start_bp: int
    end_bp: int
    length_bp: int
    start_cm: float
    end_cm: float
    length_cm: float
    match_type: str  # "full" (IBD2 / FIR) or "half" (IBD1 / HIR)
    called_sites: int
    exact_matches: int
    partial_matches: int
    mismatches: int

    @property
    def exact_pct(self) -> float:
        return (
            (100.0 * self.exact_matches / self.called_sites)
            if self.called_sites > 0
            else 0.0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chrom": self.chrom,
            "start_bp": self.start_bp,
            "end_bp": self.end_bp,
            "length_bp": self.length_bp,
            "start_cm": round(self.start_cm, 4),
            "end_cm": round(self.end_cm, 4),
            "length_cm": round(self.length_cm, 4),
            "match_type": self.match_type,
            "called_sites": self.called_sites,
            "exact_matches": self.exact_matches,
            "partial_matches": self.partial_matches,
            "mismatches": self.mismatches,
        }


@dataclass(frozen=True)
class SegmentMatchSummary:
    """Whole-genome GEDMatch-style shared segment summary."""

    min_cm: float
    genetic_map_source: str  # "genetic_map" or "chromosome_rate_estimate"
    segments: tuple[SharedSegment, ...]
    contig_lengths: dict[str, int]
    segments_file: str | None = None
    min_snps: int = DEFAULT_MIN_SNPS
    uncalled_regions: dict[str, tuple[tuple[int, int], ...]] | None = None
    build: str | None = None
    prevent_hard_breaks: bool = False

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def total_shared_cm(self) -> float:
        return sum(s.length_cm for s in self.segments)

    @property
    def full_match_cm(self) -> float:
        return sum(s.length_cm for s in self.segments if s.match_type == "full")

    @property
    def half_match_cm(self) -> float:
        return sum(s.length_cm for s in self.segments if s.match_type == "half")

    @property
    def largest_segment_cm(self) -> float:
        return max((s.length_cm for s in self.segments), default=0.0)

    def with_segments_file(self, filename: str) -> SegmentMatchSummary:
        return SegmentMatchSummary(
            min_cm=self.min_cm,
            genetic_map_source=self.genetic_map_source,
            segments=self.segments,
            contig_lengths=self.contig_lengths,
            segments_file=filename,
            min_snps=self.min_snps,
            uncalled_regions=self.uncalled_regions,
            build=self.build,
            prevent_hard_breaks=self.prevent_hard_breaks,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "build": self.build,
            "min_cm": self.min_cm,
            "min_snps": self.min_snps,
            "prevent_hard_breaks": self.prevent_hard_breaks,
            "genetic_map_source": self.genetic_map_source,
            "segment_count": self.segment_count,
            "total_shared_cm": round(self.total_shared_cm, 2),
            "full_match_cm": round(self.full_match_cm, 2),
            "half_match_cm": round(self.half_match_cm, 2),
            "largest_segment_cm": round(self.largest_segment_cm, 2),
            "segments_file": self.segments_file,
            "segments": [s.to_dict() for s in self.segments],
        }


class GeneticMapConverter:
    """Convert 1-based physical positions (bp) to genetic positions (cM).

    Uses an installed GLIMPSE ``map.gmap.gz`` recombination map when present for
    build 38; otherwise falls back cleanly offline to per-chromosome Rutgers/HapMap
    sex-averaged cM/Mb rates.
    """

    def __init__(self, *, build: str | None = None, reflib: Path | None = None) -> None:
        self._build = (build or "").lower()
        self._reflib = reflib
        self._gmap_cache: dict[str, tuple[np.ndarray, np.ndarray] | None] = {}
        self.used_genetic_map = False

    def _load_gmap(self, canon_chrom: str) -> tuple[np.ndarray, np.ndarray] | None:
        if canon_chrom in self._gmap_cache:
            return self._gmap_cache[canon_chrom]
        if self._reflib is None or "38" not in self._build:
            self._gmap_cache[canon_chrom] = None
            return None
        gmap_path = (
            self._reflib
            / "imputation"
            / "1kGP-30x-GRCh38"
            / f"chr{canon_chrom}"
            / "map.gmap.gz"
        )
        if not gmap_path.is_file():
            self._gmap_cache[canon_chrom] = None
            return None
        import numpy as np

        positions: list[int] = []
        cms: list[float] = []
        try:
            with gzip.open(gmap_path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    if not line or line.startswith(("pos", "#")):
                        continue
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    positions.append(int(parts[0]))
                    cms.append(float(parts[2]))
        except (OSError, EOFError, ValueError, zlib.error):
            self._gmap_cache[canon_chrom] = None
            return None
        if not positions:
            self._gmap_cache[canon_chrom] = None
            return None
        pair = (
            np.asarray(positions, dtype=np.float64),
            np.asarray(cms, dtype=np.float64),
        )
        self._gmap_cache[canon_chrom] = pair
        self.used_genetic_map = True
        return pair

    def bp_to_cm(self, chrom: str, pos_bp: int, contig_len: int) -> float:
        canon = chromosome_name(chrom, prefixed=False)
        gmap = self._load_gmap(canon)
        if gmap is not None:
            import numpy as np

            return float(np.interp(float(pos_bp), gmap[0], gmap[1]))
        total_cm = _CHROM_GENETIC_CM.get(canon)
        if total_cm is not None and contig_len >= 10_000_000:
            return (pos_bp / contig_len) * total_cm
        return (pos_bp / 1_000_000.0) * _DEFAULT_CM_PER_MB

    @property
    def source_label(self) -> str:
        return "genetic_map" if self.used_genetic_map else "chromosome_rate_estimate"


class ContigSegmentTracker:
    """Streaming binned IBS tracker for one chromosome to detect shared segments.

    Accumulates per-bin counts (``exact``, ``partial``, ``mismatch``) directly
    from vectorized ``BFA_IBS_LUT`` arrays with O(contig_len / window_bp) memory.
    """

    def __init__(
        self,
        chrom: str,
        contig_len: int,
        *,
        window_bp: int = DEFAULT_WINDOW_BP,
        max_gap_bp: int = DEFAULT_MAX_GAP_BP,
    ) -> None:
        import numpy as np

        self.chrom = chrom
        self.canon_chrom = chromosome_name(chrom, prefixed=False)
        self.contig_len = contig_len
        self._compared_start = contig_len + 1
        self._compared_end = 0
        self.window_bp = max(1, min(window_bp, contig_len)) if contig_len > 0 else 1
        self.max_gap_bp = max_gap_bp
        self._n_bins = (
            (contig_len + self.window_bp - 1) // self.window_bp if contig_len > 0 else 0
        )
        self._exact = np.zeros(self._n_bins, dtype=np.uint32)
        self._partial = np.zeros(self._n_bins, dtype=np.uint32)
        self._mismatch = np.zeros(self._n_bins, dtype=np.uint32)

    @property
    def eligible_for_segments(self) -> bool:
        """Only autosomes (1-22) and X participate in GEDMatch-style IBD segments."""
        return self.canon_chrom in _KARYOGRAM_RANK

    def add_chunk(self, start1: int, ibs_cls: np.ndarray) -> None:
        """Record a contiguous chunk of ``BFA_IBS_LUT`` classifications starting at ``start1``."""
        if not self.eligible_for_segments or len(ibs_cls) == 0 or self._n_bins == 0:
            return
        import numpy as np

        start0 = start1 - 1
        n = len(ibs_cls)
        self._compared_start = min(self._compared_start, start1)
        self._compared_end = max(self._compared_end, start0 + n)
        win = self.window_bp

        # Fast path when chunk is aligned to window_bp and multiple of window_bp
        if start0 % win == 0 and n % win == 0:
            first_bin = start0 // win
            k = n // win
            reshaped = ibs_cls.reshape(k, win)
            self._exact[first_bin : first_bin + k] += np.count_nonzero(
                reshaped == IBS_EXACT, axis=1
            ).astype(np.uint32)
            self._partial[first_bin : first_bin + k] += np.count_nonzero(
                reshaped == IBS_PARTIAL, axis=1
            ).astype(np.uint32)
            self._mismatch[first_bin : first_bin + k] += np.count_nonzero(
                reshaped == IBS_MISMATCH, axis=1
            ).astype(np.uint32)
            return

        # General path: vectorized bin assignment via np.bincount
        bin_idx = (np.arange(start0, start0 + n, dtype=np.int64)) // win
        max_b = min(self._n_bins, int(bin_idx[-1]) + 1)
        min_b = int(bin_idx[0])
        rel = bin_idx - min_b
        span = max_b - min_b
        if span <= 0:
            return
        self._exact[min_b:max_b] += np.bincount(
            rel, weights=(ibs_cls == IBS_EXACT), minlength=span
        ).astype(np.uint32)
        self._partial[min_b:max_b] += np.bincount(
            rel, weights=(ibs_cls == IBS_PARTIAL), minlength=span
        ).astype(np.uint32)
        self._mismatch[min_b:max_b] += np.bincount(
            rel, weights=(ibs_cls == IBS_MISMATCH), minlength=span
        ).astype(np.uint32)

    def finalize_segments(
        self,
        converter: GeneticMapConverter,
        *,
        min_cm: float = DEFAULT_MIN_CM,
        min_snps: int = DEFAULT_MIN_SNPS,
    ) -> list[SharedSegment]:
        """Extract contiguous shared segments >= ``min_cm`` from the accumulated bins.

        Splits HIR stretches at IBD2 (full-match) / IBD1 (half-match) transitions
        so adjacent full- and half-identical regions on sibling chromosomes are
        reported separately instead of collapsing IBD2 into IBD1.
        """
        if not self.eligible_for_segments or self._n_bins == 0:
            return []

        exact = self._exact
        partial = self._partial
        mismatch = self._mismatch
        called = exact + partial + mismatch
        win = self.window_bp
        max_gap_bins = max(1, self.max_gap_bp // win)
        # Allow a single isolated sequencing-error IBS0 if surrounded by >= 500 kb of clean bins
        min_clean_run_for_error_bridge = max(1, 500_000 // win)
        state_win_bins = max(1, _WGS_STATE_WINDOW_BP // win)
        min_sites = max(2, min_snps)

        segments: list[SharedSegment] = []
        n = self._n_bins

        i = 0
        while i < n:
            if called[i] == 0 or mismatch[i] > 0:
                i += 1
                continue

            seg_start = i
            seg_end = i
            gap_run = 0
            clean_since_err = 1
            j = i + 1

            while j < n:
                if called[j] == 0:
                    gap_run += 1
                    if gap_run > max_gap_bins:
                        break
                    j += 1
                    continue

                if mismatch[j] == 0:
                    gap_run = 0
                    clean_since_err += 1
                    seg_end = j
                    j += 1
                    continue

                # Possible isolated single-base genotyping error: allow only if
                # preceded by sufficient clean stretch and followed by clean bin.
                if (
                    mismatch[j] == 1
                    and clean_since_err >= min_clean_run_for_error_bridge
                    and j + 1 < n
                    and called[j + 1] > 0
                    and mismatch[j + 1] == 0
                ):
                    gap_run = 0
                    clean_since_err = 0
                    seg_end = j
                    j += 1
                    continue

                # Hard IBS0 break
                break

            # Evaluate candidate HIR stretch [seg_start, seg_end]
            start_bp = max(self._compared_start, seg_start * win + 1)
            end_bp = min(self._compared_end, self.contig_len, (seg_end + 1) * win)
            start_cm = converter.bp_to_cm(self.chrom, start_bp, self.contig_len)
            end_cm = converter.bp_to_cm(self.chrom, end_bp, self.contig_len)
            length_cm = max(0.0, end_cm - start_cm)
            s_called_total = int(called[seg_start : seg_end + 1].sum())

            if length_cm >= min_cm and s_called_total >= min_sites:
                # Partition into windows to separate IBD2 (full) vs IBD1 (half)
                win_spans: list[tuple[int, int, str]] = []
                b = seg_start
                while b <= seg_end:
                    b_end = min(seg_end, b + state_win_bins - 1)
                    w_called = int(called[b : b_end + 1].sum())
                    if w_called > 0:
                        w_partial = int(partial[b : b_end + 1].sum())
                        state = (
                            "full"
                            if (w_partial / w_called) <= _FULL_MATCH_MAX_PARTIAL_RATE
                            else "half"
                        )
                        win_spans.append((b, b_end, state))
                    b = b_end + 1

                merged_runs = _smooth_and_merge_runs(
                    win_spans,
                    bp_bounds=lambda s_idx, e_idx: (
                        max(self._compared_start, s_idx * win + 1),
                        min(self._compared_end, self.contig_len, (e_idx + 1) * win),
                    ),
                    site_count=lambda s_idx, e_idx: int(
                        called[s_idx : e_idx + 1].sum()
                    ),
                    converter=converter,
                    chrom=self.chrom,
                    contig_len=self.contig_len,
                    min_sub_cm=min_cm,
                    min_sub_sites=min_sites,
                )

                for r_start, r_end, r_state in merged_runs:
                    r_exact = int(exact[r_start : r_end + 1].sum())
                    r_partial = int(partial[r_start : r_end + 1].sum())
                    r_mismatch = int(mismatch[r_start : r_end + 1].sum())
                    r_called = r_exact + r_partial + r_mismatch
                    if r_called <= 0:
                        continue
                    r_start_bp = max(self._compared_start, r_start * win + 1)
                    r_end_bp = min(
                        self._compared_end, self.contig_len, (r_end + 1) * win
                    )
                    r_start_cm = converter.bp_to_cm(
                        self.chrom, r_start_bp, self.contig_len
                    )
                    r_end_cm = converter.bp_to_cm(self.chrom, r_end_bp, self.contig_len)
                    segments.append(
                        SharedSegment(
                            chrom=self.chrom,
                            start_bp=r_start_bp,
                            end_bp=r_end_bp,
                            length_bp=r_end_bp - r_start_bp + 1,
                            start_cm=r_start_cm,
                            end_cm=r_end_cm,
                            length_cm=max(0.0, r_end_cm - r_start_cm),
                            match_type=r_state,
                            called_sites=r_called,
                            exact_matches=r_exact,
                            partial_matches=r_partial,
                            mismatches=r_mismatch,
                        )
                    )

            i = max(j + 1, seg_end + 1)

        return segments

    def uncalled_intervals(
        self, *, min_gap_bp: int = _LARGE_UNCALLED_GAP_BP
    ) -> tuple[tuple[int, int], ...]:
        """Return 1-based inclusive intervals of large uncalled / N stretches (>= ``min_gap_bp``)
        within the actually compared region."""
        if (
            not self.eligible_for_segments
            or self._n_bins == 0
            or self._compared_end < self._compared_start
        ):
            return ()
        called = self._exact + self._partial + self._mismatch
        win = self.window_bp
        n = self._n_bins
        first_bin = max(0, (self._compared_start - 1) // win)
        last_bin = min(n - 1, (self._compared_end - 1) // win)
        intervals: list[tuple[int, int]] = []
        i = first_bin
        while i <= last_bin:
            if called[i] != 0:
                i += 1
                continue
            start_bin = i
            while i <= last_bin and called[i] == 0:
                i += 1
            start_bp = max(self._compared_start, start_bin * win + 1)
            end_bp = min(self._compared_end, self.contig_len, i * win)
            if end_bp - start_bp + 1 >= min_gap_bp:
                intervals.append((start_bp, end_bp))
        return tuple(intervals)


def _smooth_and_merge_runs(
    win_spans: list[tuple[int, int, str]],
    *,
    bp_bounds: Any,
    site_count: Any,
    converter: GeneticMapConverter,
    chrom: str,
    contig_len: int,
    min_sub_cm: float,
    min_sub_sites: int = 2,
) -> list[tuple[int, int, str]]:
    """Smooth single-window state flips, merge adjacent runs, and absorb sub-threshold slivers."""
    if not win_spans:
        return []
    # 1. Smooth lone single-window flips sandwiched between matching neighbors.
    states = [s for _, _, s in win_spans]
    for idx in range(1, len(states) - 1):
        if states[idx - 1] == states[idx + 1] and states[idx] != states[idx - 1]:
            states[idx] = states[idx - 1]

    # 2. Merge contiguous windows with the same state.
    runs: list[list[Any]] = []
    for (w_start, w_end, _), st in zip(win_spans, states, strict=True):
        if runs and runs[-1][2] == st:
            runs[-1][1] = w_end
        else:
            runs.append([w_start, w_end, st])

    if len(runs) <= 1 or (min_sub_cm <= 0 and min_sub_sites <= 1):
        return [(int(r[0]), int(r[1]), str(r[2])) for r in runs]

    # 3. Absorb any sub-run below min_sub_cm or min_sub_sites into its neighboring run
    #    so every emitted segment strictly meets both reporting thresholds.
    changed = True
    while changed and len(runs) > 1:
        changed = False
        for idx, run in enumerate(runs):
            s_bp, e_bp = bp_bounds(run[0], run[1])
            cm = max(
                0.0,
                converter.bp_to_cm(chrom, e_bp, contig_len)
                - converter.bp_to_cm(chrom, s_bp, contig_len),
            )
            sites = int(site_count(run[0], run[1]))
            if cm < min_sub_cm or sites < min_sub_sites:
                if idx > 0:
                    runs[idx - 1][1] = run[1]
                    del runs[idx]
                else:
                    runs[1][0] = run[0]
                    del runs[0]
                # Re-merge adjacent runs that now share the same state.
                merged: list[list[Any]] = []
                for r in runs:
                    if merged and merged[-1][2] == r[2]:
                        merged[-1][1] = r[1]
                    else:
                        merged.append(r)
                runs = merged
                changed = True
                break

    return [(int(r[0]), int(r[1]), str(r[2])) for r in runs]


def _karyogram_contig_lengths(build: str | None) -> dict[str, int]:
    """Return canonical chromosome lengths (1-22, X) for ``build``, if known."""
    canon = canonical_build(build) if build else None
    if canon == "hg18":
        lengths = dict(_BUILD36_AUTOSOME_LENGTHS)
    else:
        lengths = dict(autosome_lengths(canon) or {}) if canon else {}
    par = get_par_regions(build) if build else None
    if par is not None and par.x_length > 0:
        lengths["X"] = par.x_length
    return lengths


def detect_marker_segments(
    markers_by_chrom: Mapping[str, Sequence[tuple[int, int]]],
    *,
    build: str | None = None,
    reflib: Path | None = None,
    min_cm: float = DEFAULT_MIN_CM,
    min_snps: int = DEFAULT_MIN_SNPS,
    max_gap_bp: int | None = None,
    prevent_hard_breaks: bool = False,
    full_match_max_partial_rate: float = _MARKER_FULL_MATCH_MAX_PARTIAL_RATE,
    min_clean_markers_for_error_bridge: int = _MARKER_ERROR_BRIDGE_CLEAN_SNPS,
) -> SegmentMatchSummary:
    """Detect GEDMatch-style shared segments from sparse marker IBS calls.

    ``markers_by_chrom`` maps chromosome names (``1``–``22``, ``X``, ``XY``, or
    ``chr``-prefixed equivalents) to ``(pos_1based, ibs_cls)`` pairs where
    ``ibs_cls`` is ``IBS_EXACT``, ``IBS_PARTIAL``, or ``IBS_MISMATCH``.
    """
    eff_max_gap = (
        max_gap_bp
        if max_gap_bp is not None
        else (
            PREVENT_HARD_BREAKS_MAX_GAP_BP
            if prevent_hard_breaks
            else DEFAULT_MAX_GAP_BP
        )
    )
    grouped: dict[str, list[tuple[int, int]]] = {}
    for raw_chrom, entries in markers_by_chrom.items():
        if not entries:
            continue
        upper = raw_chrom.strip().upper()
        canon = (
            "X" if upper in {"XY", "25"} else chromosome_name(raw_chrom, prefixed=False)
        )
        if canon not in _KARYOGRAM_RANK:
            continue
        grouped.setdefault(canon, []).extend(entries)

    ref_lengths = _karyogram_contig_lengths(build)
    if not ref_lengths and any(
        pos >= _HUMAN_SCALE_MIN_POS
        for entries in grouped.values()
        for pos, _ in entries
    ):
        ref_lengths = _karyogram_contig_lengths("GRCh38")

    converter = GeneticMapConverter(build=build, reflib=reflib)
    contig_lengths: dict[str, int] = {}
    uncalled_by_chrom: dict[str, tuple[tuple[int, int], ...]] = {}
    all_segments: list[SharedSegment] = []
    min_markers = max(2, min_snps)

    for canon in _KARYOGRAM_ORDER:
        raw_entries = grouped.get(canon)
        if not raw_entries:
            continue
        markers = sorted(raw_entries, key=lambda item: item[0])
        max_pos = markers[-1][0]
        contig_len = max(ref_lengths.get(canon, 0), max_pos)
        contig_lengths[canon] = contig_len

        # Detect large uncalled / N-gap regions (e.g. acrocentric p-arms on chr13-15, centromeres).
        gaps: list[tuple[int, int]] = []
        if markers[0][0] - 1 >= _LARGE_UNCALLED_GAP_BP:
            gaps.append((1, markers[0][0] - 1))
        for idx_g in range(1, len(markers)):
            g_start = markers[idx_g - 1][0] + 1
            g_end = markers[idx_g][0] - 1
            if g_end - g_start + 1 >= _LARGE_UNCALLED_GAP_BP:
                gaps.append((g_start, g_end))
        if contig_len - markers[-1][0] >= _LARGE_UNCALLED_GAP_BP:
            gaps.append((markers[-1][0] + 1, contig_len))
        if gaps:
            uncalled_by_chrom[canon] = tuple(gaps)

        n = len(markers)
        i = 0
        while i < n:
            if markers[i][1] == IBS_MISMATCH:
                i += 1
                continue

            seg_start = i
            seg_end = i
            clean_since_err = 1
            j = i + 1

            while j < n:
                pos_j, cls_j = markers[j]
                if pos_j - markers[j - 1][0] > eff_max_gap:
                    break

                if cls_j != IBS_MISMATCH:
                    clean_since_err += 1
                    seg_end = j
                    j += 1
                    continue

                # Bridge an isolated single-marker genotyping error when
                # preceded by a clean stretch and followed by clean markers.
                has_next_clean = (
                    j + 1 < n
                    and markers[j + 1][0] - pos_j <= eff_max_gap
                    and markers[j + 1][1] != IBS_MISMATCH
                )
                next_after_not_err = (
                    j + 2 >= n
                    or markers[j + 2][0] - markers[j + 1][0] > eff_max_gap
                    or markers[j + 2][1] != IBS_MISMATCH
                )
                if (
                    clean_since_err >= min_clean_markers_for_error_bridge
                    and has_next_clean
                    and next_after_not_err
                ):
                    clean_since_err = 0
                    seg_end = j
                    j += 1
                    continue

                break

            s_called = seg_end - seg_start + 1
            if s_called >= min_markers:
                start_bp = markers[seg_start][0]
                end_bp = markers[seg_end][0]
                start_cm = converter.bp_to_cm(canon, start_bp, contig_len)
                end_cm = converter.bp_to_cm(canon, end_bp, contig_len)
                length_cm = max(0.0, end_cm - start_cm)
                if length_cm >= min_cm:
                    # Partition into windows to separate IBD2 (full) vs IBD1 (half)
                    win_spans: list[tuple[int, int, str]] = []
                    if s_called < 2 * _MARKER_STATE_WINDOW_SNPS:
                        w_partial = sum(
                            1
                            for _, cls_k in markers[seg_start : seg_end + 1]
                            if cls_k == IBS_PARTIAL
                        )
                        st = (
                            "full"
                            if (w_partial / s_called) <= full_match_max_partial_rate
                            else "half"
                        )
                        win_spans.append((seg_start, seg_end, st))
                    else:
                        k = seg_start
                        while k <= seg_end:
                            k_end = min(seg_end, k + _MARKER_STATE_WINDOW_SNPS - 1)
                            w_cnt = k_end - k + 1
                            w_partial = sum(
                                1
                                for _, cls_k in markers[k : k_end + 1]
                                if cls_k == IBS_PARTIAL
                            )
                            st = (
                                "full"
                                if (w_partial / w_cnt) <= full_match_max_partial_rate
                                else "half"
                            )
                            win_spans.append((k, k_end, st))
                            k = k_end + 1

                    merged_runs = _smooth_and_merge_runs(
                        win_spans,
                        bp_bounds=lambda s_idx, e_idx, m=markers: (
                            m[s_idx][0],
                            m[e_idx][0],
                        ),
                        site_count=lambda s_idx, e_idx: e_idx - s_idx + 1,
                        converter=converter,
                        chrom=canon,
                        contig_len=contig_len,
                        min_sub_cm=min_cm,
                        min_sub_sites=min_markers,
                    )

                    for r_start, r_end, r_state in merged_runs:
                        r_exact = 0
                        r_partial = 0
                        r_mismatch = 0
                        for _, cls_k in markers[r_start : r_end + 1]:
                            if cls_k == IBS_EXACT:
                                r_exact += 1
                            elif cls_k == IBS_PARTIAL:
                                r_partial += 1
                            elif cls_k == IBS_MISMATCH:
                                r_mismatch += 1
                        r_called = r_exact + r_partial + r_mismatch
                        r_start_bp = markers[r_start][0]
                        r_end_bp = markers[r_end][0]
                        r_start_cm = converter.bp_to_cm(canon, r_start_bp, contig_len)
                        r_end_cm = converter.bp_to_cm(canon, r_end_bp, contig_len)
                        all_segments.append(
                            SharedSegment(
                                chrom=canon,
                                start_bp=r_start_bp,
                                end_bp=r_end_bp,
                                length_bp=r_end_bp - r_start_bp + 1,
                                start_cm=r_start_cm,
                                end_cm=r_end_cm,
                                length_cm=max(0.0, r_end_cm - r_start_cm),
                                match_type=r_state,
                                called_sites=r_called,
                                exact_matches=r_exact,
                                partial_matches=r_partial,
                                mismatches=r_mismatch,
                            )
                        )

            i = max(j, seg_end + 1)
            if i < n and markers[i][1] == IBS_MISMATCH:
                i += 1

    return SegmentMatchSummary(
        min_cm=min_cm,
        genetic_map_source=converter.source_label,
        segments=tuple(all_segments),
        contig_lengths=contig_lengths,
        min_snps=min_snps,
        uncalled_regions=uncalled_by_chrom or None,
        build=major_build_name(build),
        prevent_hard_breaks=prevent_hard_breaks,
    )


def write_segments_csv(dest: Path, summary: SegmentMatchSummary) -> None:
    """Write GEDMatch-style shared segments to a downloadable UTF-8 CSV file."""
    build_label = major_build_name(summary.build) or summary.build or "Unknown"
    with dest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "build",
                "chrom",
                "start_bp",
                "end_bp",
                "length_bp",
                "start_cm",
                "end_cm",
                "length_cm",
                "match_type",
                "called_sites",
                "exact_matches",
                "partial_matches",
                "mismatches",
            ]
        )
        for seg in summary.segments:
            writer.writerow(
                [
                    build_label,
                    seg.chrom,
                    seg.start_bp,
                    seg.end_bp,
                    seg.length_bp,
                    f"{seg.start_cm:.4f}",
                    f"{seg.end_cm:.4f}",
                    f"{seg.length_cm:.4f}",
                    seg.match_type,
                    seg.called_sites,
                    seg.exact_matches,
                    seg.partial_matches,
                    seg.mismatches,
                ]
            )


def render_segment_painter_html(summary: SegmentMatchSummary) -> str:
    """Render a CSP-safe GEDMatch-style chromosome comparison graphic and table."""
    esc = html.escape
    by_canon: dict[str, list[SharedSegment]] = {}
    for seg in summary.segments:
        canon = chromosome_name(seg.chrom, prefixed=False)
        by_canon.setdefault(canon, []).append(seg)

    lengths_by_canon: dict[str, int] = {}
    for chrom, length in summary.contig_lengths.items():
        canon = chromosome_name(chrom, prefixed=False)
        if canon in _KARYOGRAM_RANK and length > 0:
            lengths_by_canon[canon] = max(lengths_by_canon.get(canon, 0), length)

    uncalled_by_canon: dict[str, list[tuple[int, int]]] = {}
    for chrom, intervals in (summary.uncalled_regions or {}).items():
        canon = chromosome_name(chrom, prefixed=False)
        if canon in _KARYOGRAM_RANK:
            uncalled_by_canon.setdefault(canon, []).extend(intervals)

    chroms = [c for c in _KARYOGRAM_ORDER if c in lengths_by_canon]
    max_len = max((lengths_by_canon[c] for c in chroms), default=1)
    has_uncalled = any(uncalled_by_canon.get(c) for c in chroms)
    hatch_bg = (
        "repeating-linear-gradient(-45deg,#cbd5e1,#cbd5e1 3px,#f1f5f9 3px,#f1f5f9 6px)"
    )

    rows_html: list[str] = []
    for canon in chroms:
        c_len = lengths_by_canon[canon]
        bar_width_pct = max(2.0, (100.0 * c_len) / max_len)
        segs = by_canon.get(canon, [])
        seg_divs: list[str] = []
        for seg in segs:
            left_pct = max(0.0, min(100.0, (100.0 * (seg.start_bp - 1)) / c_len))
            width_pct = max(
                0.35, min(100.0 - left_pct, (100.0 * seg.length_bp) / c_len)
            )
            color = "#16a34a" if seg.match_type == "full" else "#2563eb"
            kind_lbl = "Full (IBD2)" if seg.match_type == "full" else "Half (IBD1)"
            title = (
                f"chr{canon}: {seg.start_bp:,}-{seg.end_bp:,} bp "
                f"({seg.length_cm:.2f} cM, {kind_lbl})"
            )
            seg_divs.append(
                f'<div title="{esc(title)}" style="position:absolute;top:0;bottom:0;'
                f"left:{left_pct:.3f}%;width:{width_pct:.3f}%;background:{color};"
                '"></div>'
            )
        # Render hatched uncalled / N gaps above segment bars so bridged N regions
        # remain visibly marked with accessible tooltips when Prevent Hard Breaks is on.
        for u_start, u_end in uncalled_by_canon.get(canon, ()):
            u_left = max(0.0, min(100.0, (100.0 * (u_start - 1)) / c_len))
            u_width = max(
                0.35, min(100.0 - u_left, (100.0 * (u_end - u_start + 1)) / c_len)
            )
            u_mb = (u_end - u_start + 1) / 1_000_000.0
            u_title = (
                f"chr{canon}: {u_start:,}-{u_end:,} bp "
                f"(Uncalled / N region, {u_mb:.1f} Mb)"
            )
            seg_divs.append(
                f'<div title="{esc(u_title)}" style="position:absolute;top:0;bottom:0;'
                f"left:{u_left:.3f}%;width:{u_width:.3f}%;background:{hatch_bg};z-index:1;"
                '"></div>'
            )
        chr_cm = sum(s.length_cm for s in segs)
        cm_label = f"{chr_cm:.1f} cM" if chr_cm > 0 else "—"
        rows_html.append(
            '<div style="display:flex;align-items:center;gap:8px;margin:3px 0;font-size:12px;">'
            f'<div style="width:28px;text-align:right;font-weight:600;color:#334155;">{esc(canon)}</div>'
            '<div style="flex:1;position:relative;height:14px;">'
            f'<div style="position:relative;width:{bar_width_pct:.2f}%;height:14px;'
            'background:#e5e7eb;border-radius:3px;overflow:hidden;border:1px solid #cbd5e1;">'
            f"{''.join(seg_divs)}"
            "</div></div>"
            f'<div style="width:68px;text-align:right;color:#475569;font-variant-numeric:tabular-nums;">{esc(cm_label)}</div>'
            "</div>"
        )

    uncalled_legend = (
        '<span><span style="display:inline-block;width:12px;height:12px;'
        "background:repeating-linear-gradient(-45deg,#cbd5e1,#cbd5e1 2px,#f1f5f9 2px,#f1f5f9 4px);"
        'border:1px solid #94a3b8;border-radius:2px;vertical-align:middle;margin-right:4px;">'
        "</span>Uncalled / N Region</span>"
        if has_uncalled
        else ""
    )

    build_label = major_build_name(summary.build) or summary.build or "Unknown"
    build_prefix = f"{esc(build_label)} &middot; " if summary.build else ""

    painter_html = (
        '<div style="margin:12px 0;padding:12px;background:#fff;border:1px solid #d8dee6;border-radius:6px;">'
        '<div style="display:flex;flex-wrap:wrap;gap:14px;align-items:center;margin-bottom:10px;font-size:12px;color:#334155;">'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#16a34a;border-radius:2px;vertical-align:middle;margin-right:4px;"></span>Full Match (IBD2 / FIR)</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#2563eb;border-radius:2px;vertical-align:middle;margin-right:4px;"></span>Half Match (IBD1 / HIR)</span>'
        '<span><span style="display:inline-block;width:12px;height:12px;background:#e5e7eb;border:1px solid #cbd5e1;border-radius:2px;vertical-align:middle;margin-right:4px;"></span>No Match</span>'
        f"{uncalled_legend}"
        f'<span style="margin-left:auto;font-weight:600;">{build_prefix}Total: {summary.total_shared_cm:.2f} cM across {summary.segment_count:,} segment(s) (&ge; {summary.min_cm:g} cM, &ge; {summary.min_snps:,} SNPs)</span>'
        "</div>"
        f"{''.join(rows_html)}"
        "</div>"
        if rows_html
        else ""
    )

    csv_link = ""
    if summary.segments_file:
        fn = esc(summary.segments_file)
        csv_link = (
            f'<p style="margin:6px 0 10px;font-size:13px;">'
            f'Segment data CSV: <a href="{fn}" download="{fn}">{fn}</a></p>'
        )

    if summary.segment_count == 0:
        table_html = (
            f"<p class='muted-note' style='font-size:13px;color:var(--muted,#64748b);'>"
            f"No shared segments &ge; {summary.min_cm:g} cM (&ge; {summary.min_snps:,} SNPs) detected.</p>"
        )
    elif summary.segment_count > _INLINE_SEGMENT_TABLE_LIMIT:
        table_html = (
            f"<p class='muted-note' style='font-size:13px;color:var(--muted,#64748b);'>"
            f"{summary.segment_count:,} shared segments found &mdash; the segment table "
            "is too large to display here. Look in the CSV file referenced above.</p>"
        )
    else:
        seg_table_rows: list[str] = []
        for seg in summary.segments:
            badge = "Full (IBD2)" if seg.match_type == "full" else "Half (IBD1)"
            seg_table_rows.append(
                "<tr>"
                f"<td>{esc(seg.chrom)}</td>"
                f"<td class='num'>{seg.start_bp:,}</td>"
                f"<td class='num'>{seg.end_bp:,}</td>"
                f"<td class='num'>{seg.length_cm:.2f}</td>"
                f"<td class='num'>{seg.length_bp / 1_000_000.0:.2f}</td>"
                f"<td>{esc(badge)}</td>"
                f"<td class='num'>{seg.called_sites:,}</td>"
                f"<td class='num'>{seg.exact_pct:.2f}%</td>"
                "</tr>"
            )
        table_html = (
            '<table class="cfa-table"><thead><tr>'
            "<th>Chrom</th><th>Start (bp)</th><th>End (bp)</th>"
            "<th>Length (cM)</th><th>Length (Mb)</th><th>Type</th>"
            "<th>Called Sites</th><th>Exact %</th>"
            f"</tr></thead><tbody>{''.join(seg_table_rows)}</tbody></table>"
        )

    map_note = (
        "Recombination map (interpolated cM)"
        if summary.genetic_map_source == "genetic_map"
        else "Per-chromosome genetic length estimate (offline)"
    )
    build_row = (
        f'<tr><th style="white-space:nowrap;">Compare Build</th><td>{esc(build_label)}</td></tr>'
        if summary.build
        else ""
    )
    hb_note = ", prevent hard breaks" if summary.prevent_hard_breaks else ""
    summary_stats = (
        '<table class="cfa-meta"><tbody>'
        f"{build_row}"
        f'<tr><th style="white-space:nowrap;">Shared Segments</th><td>{summary.segment_count:,} (&ge; {summary.min_cm:g} cM, &ge; {summary.min_snps:,} SNPs{hb_note})</td></tr>'
        f"<tr><th>Total Shared DNA</th><td>{summary.total_shared_cm:.2f} cM "
        f"(Full / IBD2: {summary.full_match_cm:.2f} cM | Half / IBD1: {summary.half_match_cm:.2f} cM)</td></tr>"
        f"<tr><th>Largest Segment</th><td>{summary.largest_segment_cm:.2f} cM</td></tr>"
        f"<tr><th>Genetic Map</th><td>{esc(map_note)}</td></tr>"
        "</tbody></table>"
    )

    return (
        "<h3>Shared DNA Segments (GEDMatch-style)</h3>"
        f"{summary_stats}"
        f"{painter_html}"
        f"{csv_link}"
        f"{table_html}"
    )
