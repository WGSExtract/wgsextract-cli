"""The ``--closest`` ranking input from an all-sites VCF or gVCF on the rCRS.

A VCF lists what a caller decided, not every read, so only positions a record
calls count as evidence: a position no record covers is uncalled, never
reference. Consensus FASTA input arrives here as the gVCF it converts to.
Rules: docs/mitochondrial-comparison.md.
"""

from __future__ import annotations

import gzip
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.mt_closest import (
    INDEL_KINDS,
    MtMixedSite,
    MtSampleHaplotype,
    assemble_sample,
)
from wgsextract_cli.core.mt_heteroplasmy import (
    HOMOPLASMIC_LEVEL,
    MIN_DEPTH,
    SUPPORTED_LEVEL,
)

# ALT alleles that stand for "any other allele" rather than one the caller saw.
_UNSPECIFIED_ALTS = frozenset({".", "<*>", "<NON_REF>", "<X>"})
_PASSING_FILTERS = frozenset({"PASS", "."})
_BASES = frozenset("ACGT")


@dataclass(frozen=True)
class MtVcfSample:
    """A sample read from VCF records, and what those records couldn't show."""

    sample: MtSampleHaplotype
    # Called positions whose records give no read depth to check.
    positions_without_depth: int
    # Differences whose records give no allele fraction, so a mixture the
    # caller reported as one allele can't be told from a homoplasmy.
    differences_without_level: int
    has_reference_calls: bool


@dataclass(frozen=True)
class _Record:
    position: int
    ref: str
    alts: tuple[str, ...]
    filters: frozenset[str]
    info: Mapping[str, str]
    values: Mapping[str, str]
    # mutserve lists allele fractions as the genotype does (2/1:0.7,0.3 gives
    # ALT 2 70%), other callers as the ALT column does.
    genotype_order: bool

    @property
    def names_indel(self) -> bool:
        return any(
            set(alt) <= _BASES and len(alt) != len(self.ref) for alt in self.alts
        )

    @property
    def genotype(self) -> tuple[int, ...] | None:
        """The called allele indexes, or None for a full or partial no-call."""
        alleles = self.values.get("GT", ".").replace("|", "/").split("/")
        if not all(a.isascii() and a.isdigit() for a in alleles):
            return None
        called = tuple(int(a) for a in alleles)
        return called if max(called) <= len(self.alts) else None

    @property
    def depth(self) -> int | None:
        """The lowest depth the record gives: a gVCF block's minimum if any."""
        for source, key in (
            (self.values, "MIN_DP"),
            (self.info, "MinDP"),
            (self.info, "MIN_DP"),
            (self.values, "DP"),
            (self.info, "DP"),
        ):
            value = source.get(key, "")
            if value.isascii() and value.isdigit():
                return int(value)
        return None

    @property
    def reference_span(self) -> range:
        """What a reference call covers: its block, or its first base. The
        depth of a multi-base REF describes its anchor, not the rest."""
        end = self.info.get("END", "")
        last = int(end) if end.isascii() and end.isdigit() else self.position
        return range(self.position, max(last, self.position) + 1)

    @property
    def span(self) -> range:
        """Every position the record is about: its REF and its block."""
        stop = max(self.position + len(self.ref), self.reference_span.stop)
        return range(self.position, stop)

    def levels(self, called: Sequence[int]) -> dict[int, float]:
        """Each ALT's share of the reads, by allele index, where given."""
        count = len(self.alts)
        fractions = _numbers(self.values.get("AF") or self.values.get("VAF"))
        if any(fraction > 1 for fraction in fractions):
            fractions = []
        carried = list(dict.fromkeys(allele for allele in called if allele))
        if len(fractions) == count and not (
            self.genotype_order and len(carried) == count
        ):
            return dict(enumerate(fractions, 1))
        if fractions and len(fractions) == len(carried):
            order = carried if self.genotype_order else sorted(carried)
            return dict(zip(order, fractions, strict=True))
        reads = _numbers(self.values.get("AD"))
        if len(reads) == count + 1 and sum(reads) > 0:
            return {i: n / sum(reads) for i, n in enumerate(reads) if i}
        # bcftools: REF forward and reverse, then ALT forward and reverse.
        strands = _numbers(self.info.get("DP4"))
        if count == 1 and len(strands) == 4 and sum(strands) > 0:
            return {1: sum(strands[2:]) / sum(strands)}
        return {}


def _numbers(text: str | None) -> list[float]:
    """A comma-separated list of non-negative numbers; empty if any isn't."""
    try:
        numbers = [float(part) for part in (text or "").split(",")]
    except ValueError:
        return []
    return numbers if all(math.isfinite(n) and n >= 0 for n in numbers) else []


def _read_records(path: Path, *, use_info: bool) -> list[_Record]:
    opener = gzip.open if path.suffix in {".gz", ".bgz"} else open
    records = []
    mutserve = single_af = False
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            # mutserve names itself, and declares its AF text as one value.
            mutserve |= line.startswith("##Mutserve=")
            single_af |= line.startswith("##FORMAT=<ID=AF,Number=1,")
            if line.startswith("#") or not line.strip():
                continue
            fields = line.rstrip("\r\n").split("\t")
            if len(fields) != 10:
                raise ValueError("--closest needs a VCF with one sample's genotypes")
            info = dict(
                item.split("=", 1) for item in fields[7].split(";") if "=" in item
            )
            if not use_info:
                # Cohort totals, not this sample's; END still bounds the block.
                info = {key: value for key, value in info.items() if key == "END"}
            records.append(
                _Record(
                    position=int(fields[1]),
                    ref=fields[3].upper(),
                    alts=tuple(alt.upper() for alt in fields[4].split(",")),
                    filters=frozenset(fields[6].split(";")),
                    info=info,
                    values=dict(
                        zip(fields[8].split(":"), fields[9].split(":"), strict=False)
                    ),
                    genotype_order=mutserve and single_af,
                )
            )
    return records


def sample_from_vcf(path: Path, *, use_info: bool = True) -> MtVcfSample:
    """One sample's chrM records, called on the rCRS, as a ranking input.

    A record makes its positions callable when it passes its filters, has a
    full genotype and, where it gives a depth, at least ``MIN_DEPTH`` reads.
    An ALT at ``HOMOPLASMIC_LEVEL`` or above is a difference and one from
    ``SUPPORTED_LEVEL`` a mixed site, as for mutserve's calls. Without allele
    fractions the genotype decides: one allele is a difference, several are
    mixed. Records without a single indel mean the caller skipped them, as
    bcftools does above its ``mpileup -L`` depth: the rCRS's 3107 placeholder
    or the 303-315 C tract gives nearly every sample one. ``use_info=False`` ignores INFO depths, which cover every sample of
    the file a multi-sample VCF's column came from.
    """
    called_positions: set[int] = set()
    measured: set[int] = set()
    uncalled: set[int] = set()
    events: list[tuple[int, str, str]] = []
    mixed: list[MtMixedSite] = []
    without_level = 0
    reference_calls = False
    records = _read_records(path, use_info=use_info)
    for record in records:
        called = record.genotype
        reference = called is not None and not any(called)
        # DeepVariant marks its reference calls RefCall.
        passing = record.filters <= (
            _PASSING_FILTERS | {"RefCall"} if reference else _PASSING_FILTERS
        )
        if called is None or not passing:
            uncalled.update(record.span)
            continue
        span = record.reference_span if reference else record.span
        depth = record.depth
        if depth is not None and depth < MIN_DEPTH:
            # A thin reference record adds nothing, but another record may
            # still cover the position, as a deletion's does its deleted bases.
            if not reference:
                uncalled.update(span)
            continue
        levels = record.levels(called)
        if set(record.alts) <= _UNSPECIFIED_ALTS and reference:
            reference_calls = True
        for index, alt in enumerate(record.alts, 1):
            level = levels.get(index)
            if alt in _UNSPECIFIED_ALTS or not set(alt) <= _BASES:
                # Reads of an allele the record doesn't spell out, or a called
                # <DEL> or *: there is no sequence to compare.
                if index in called or (level or 0) >= SUPPORTED_LEVEL:
                    uncalled.update(span)
            elif level is None:
                if index not in called:
                    continue
                if set(called) == {index}:
                    events.append((record.position, record.ref, alt))
                    without_level += 1
                else:
                    mixed.append(MtMixedSite(record.position, record.ref, alt, None))
            elif level >= HOMOPLASMIC_LEVEL and index in called:
                events.append((record.position, record.ref, alt))
            elif HOMOPLASMIC_LEVEL > level >= SUPPORTED_LEVEL:
                mixed.append(MtMixedSite(record.position, record.ref, alt, level))
            elif level >= HOMOPLASMIC_LEVEL or set(called) == {index}:
                # The genotype and the reads disagree about the allele.
                uncalled.update(record.span)
        called_positions.update(span)
        if depth is not None:
            measured.update(span)
    sample = assemble_sample(
        called_positions - uncalled,
        events,
        mixed,
        "VCF",
        frozenset() if any(r.names_indel for r in records) else INDEL_KINDS,
    )
    return MtVcfSample(
        sample,
        len(sample.callable_positions - measured),
        without_level,
        reference_calls,
    )
