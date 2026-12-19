"""Canonical rCRS alleles shared by VCF and SAM2/HaploGrep notation.

Coordinates are linear, 1-based rCRS coordinates; indels never move across the
16,569/1 origin. This normalizes individual alleles, not an alignment of a
whole haplotype. Adjacent deletions and indexed insertions in a notation list
are joined before normalization, so a multi-base indel stays one event.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from itertools import pairwise
from typing import NamedTuple

from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences


class MtVariant(NamedTuple):
    """A minimal, left-aligned, biallelic VCF-style rCRS variant."""

    position: int
    ref: str
    alt: str


class MtPlaceholderVariantError(ValueError):
    """An edit of only rCRS's 3107 placeholder is not comparable on either side."""


def normalize_variant(position: int, ref: str, alt: str) -> MtVariant:
    """Left-normalize an explicit rCRS REF/ALT allele, without external tools.

    Strip matching suffixes, extending left when either allele would become
    empty, then strip redundant prefixes while retaining a VCF anchor. This
    is the bcftools-style linear normalization rule. Unknown/mixed alleles,
    symbolic alleles, reference calls and REF mismatches are rejected rather
    than converted into evidence of a reference match. Edits whose changed REF
    footprint is exactly the 3107 placeholder raise MtPlaceholderVariantError,
    so callers can skip them on either side. An unchanged N anchor is allowed;
    deleting a real base just after it uses a right anchor and never shifts
    across the placeholder.
    """
    sequence = pinned_sequences()[0]
    ref, alt = ref.upper(), alt.upper()
    if not ref or not alt:
        raise ValueError("mtDNA normalization requires explicit A/C/G/T REF and ALT")
    if position < 1 or position + len(ref) - 1 > len(sequence):
        raise ValueError("mtDNA variant is outside the linear rCRS sequence")
    if sequence[position - 1 : position - 1 + len(ref)] != ref:
        raise ValueError("mtDNA REF allele does not match rCRS")
    if ref == alt:
        raise ValueError("mtDNA reference calls are not variants")
    # Ignore unchanged padding when deciding whether N is the edit or an anchor.
    changed_position = position
    changed_ref, changed_alt = ref, alt
    while changed_ref and changed_alt and changed_ref[0] == changed_alt[0]:
        changed_position += 1
        changed_ref, changed_alt = changed_ref[1:], changed_alt[1:]
    while changed_ref and changed_alt and changed_ref[-1] == changed_alt[-1]:
        changed_ref, changed_alt = changed_ref[:-1], changed_alt[:-1]
    if (
        changed_position == 3107
        and changed_ref == "N"
        and not set(changed_alt) - set("ACGT")
    ):
        raise MtPlaceholderVariantError(
            "mtDNA 3107 placeholder-only event is not comparable"
        )
    if set(changed_ref + changed_alt) - set("ACGT"):
        raise ValueError("mtDNA normalization requires explicit A/C/G/T REF and ALT")
    while ref[-1] == alt[-1]:
        if min(len(ref), len(alt)) == 1:
            if position == 1 or sequence[position - 2] not in "ACGT":
                break
            position -= 1
            previous = sequence[position - 1]
            ref, alt = previous + ref, previous + alt
        ref, alt = ref[:-1], alt[:-1]
    while min(len(ref), len(alt)) > 1 and ref[0] == alt[0]:
        position += 1
        ref, alt = ref[1:], alt[1:]
    if position == 3107 and ref[0] == alt[0] == "N":
        # Replace the placeholder left anchor with an unambiguous right anchor.
        position += 1
        ref, alt = ref[1:], alt[1:]
        right_position = position - 1 + len(ref)
        if right_position == len(sequence):
            raise ValueError(
                "mtDNA deletion after 3107 requires an available right anchor"
            )
        right_anchor = sequence[right_position]
        return normalize_variant(position, ref + right_anchor, alt + right_anchor)
    return MtVariant(position, ref, alt)


_NOTATION = re.compile(
    r"(?P<ref>[ACGT]?)(?P<position>[1-9][0-9]*)"
    r"(?:(?:-(?P<end>[1-9][0-9]*))?(?P<deletion>del|d|-)"
    r"|\.(?P<index>[1-9][0-9]*)(?P<insertion>[ACGT]+)"
    r"|(?P<alt>[ACGT]))",
    re.IGNORECASE,
)


def normalize_notation(tokens: Iterable[str]) -> tuple[MtVariant, ...]:
    """Normalize a SAM2/HaploGrep-style difference list against rCRS.

    Accept substitutions (``11778A``, ``G11778A``), deletions (``5752del``,
    ``A5747d``, ``309-`` or ``5747-5749del``), and indexed insertions
    (``315.1C``, ``315.2C``). Indexes must start at 1 without gaps. Consecutive
    deletion positions are one event. Unsupported notation, duplicate calls,
    and overlapping reference intervals raise ValueError. In particular,
    mixed bases and back-mutation annotations are not silently discarded.
    """
    sequence = pinned_sequences()[0]
    deletions: set[int] = set()
    insertions: dict[int, dict[int, str]] = {}
    substitutions: dict[int, str] = {}
    for token in tokens:
        match = _NOTATION.fullmatch(token.strip())
        if match is None:
            raise ValueError(f"Unsupported mtDNA notation: {token!r}")
        position = int(match["position"])
        if not 1 <= position <= len(sequence):
            raise ValueError("mtDNA notation is outside the linear rCRS sequence")
        if match["ref"] and match["ref"].upper() != sequence[position - 1]:
            raise ValueError("mtDNA notation reference base does not match rCRS")
        if match["deletion"]:
            end = int(match["end"] or position)
            if end < position or end > len(sequence):
                raise ValueError("Invalid mtDNA deletion interval")
            interval = set(range(position, end + 1))
            if interval & deletions:
                raise ValueError("Duplicate mtDNA deletion positions")
            deletions.update(interval)
        elif match["insertion"]:
            index = int(match["index"])
            bases = match["insertion"].upper()
            indexed = insertions.setdefault(position, {})
            for offset, base in enumerate(bases, index):
                if offset in indexed:
                    raise ValueError("Duplicate mtDNA insertion indexes")
                indexed[offset] = base
        else:
            if position in substitutions:
                raise ValueError("Duplicate mtDNA substitutions")
            substitutions[position] = match["alt"].upper()
    if deletions & (substitutions.keys() | insertions.keys()):
        raise ValueError("Overlapping mtDNA notation requires haplotype alignment")
    variants = [
        normalize_variant(position, sequence[position - 1], alt)
        for position, alt in substitutions.items()
    ]
    for position, indexed in insertions.items():
        if sorted(indexed) != list(range(1, len(indexed) + 1)):
            raise ValueError("mtDNA insertion indexes must start at 1 without gaps")
        ref = sequence[position - 1]
        alt = substitutions.get(position, ref)
        if position in substitutions:
            variants.remove(normalize_variant(position, ref, alt))
        variants.append(
            normalize_variant(
                position, ref, alt + "".join(indexed[i] for i in sorted(indexed))
            )
        )
    positions = sorted(deletions)
    i = 0
    while i < len(positions):
        start = end = positions[i]
        i += 1
        while i < len(positions) and positions[i] == end + 1:
            end = positions[i]
            i += 1
        if start > 1:
            anchor = sequence[start - 2]
            variants.append(
                normalize_variant(start - 1, sequence[start - 2 : end], anchor)
            )
        elif end < len(sequence):
            anchor = sequence[end]
            variants.append(normalize_variant(1, sequence[: end + 1], anchor))
        else:
            raise ValueError("An mtDNA deletion cannot remove the entire reference")
    variants.sort()
    for previous, current in pairwise(variants):
        if current.position < previous.position + len(previous.ref):
            raise ValueError("Overlapping mtDNA notation requires haplotype alignment")
    return tuple(variants)
