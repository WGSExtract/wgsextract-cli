"""IUPAC consensus FASTA (cFASTA) encoding, decoding, alignment, and headers.

Implements the consensus multi-FASTA (``.cfa``) convention for genetic genealogy
and simplified WGS genotype exchange:

- Standard homozygous/haploid bases: ``A``, ``C``, ``G``, ``T``
- Standard unphased heterozygous SNVs: ``R`` (AG), ``Y`` (CT), ``S`` (CG),
  ``W`` (AT), ``K`` (GT), ``M`` (AC)
- Overloaded tertiary IUPAC codes for heterozygous single-base deletions
  (unordered base + deletion): ``B`` (-A), ``D`` (-C), ``H`` (-G), ``V`` (-T)
- Homozygous deletion: ``-`` (1 bp per reference base, preserving coordinates)
- Unread / undetermined position in the sample (including reference ``N``): ``N``
- Lowercase base letter (``a``, ``c``, ``g``, ``t``, ``r``, ``y``, ``s``,
  ``w``, ``k``, ``m``, ``b``, ``d``, ``h``, ``v``) or ``=`` (lowercase ``-``):
  case changes only to signal an insertion immediately after that 1-based
  reference position; the inserted sequence lives in a trailing insertion
  contig ``<chrom>_<pos>``.
- Extended microarray indel codes: ``I`` (II), ``E`` (DD), ``L`` (DI).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from wgsextract_cli.core.utils import WGSExtractError

CONSENSUS_FASTA_FORMAT_VERSION = "wgse-consensus-fasta/1"
HAPLOID_FASTA_FORMAT_VERSION = "wgse-haploid-fasta/1"

CANONICAL_BASES = frozenset({"A", "C", "G", "T"})
HAPLOID_INSERTION_FLAG_UPPER = CANONICAL_BASES
HAPLOID_INSERTION_FLAG_LOWER = frozenset(ch.lower() for ch in CANONICAL_BASES)
HET_DELETION_CODES = frozenset({"B", "D", "H", "V"})
DELETION_CHARS = frozenset({"-", "=", "B", "D", "H", "V"})
INSERTION_FLAG_UPPER = frozenset(
    {"A", "C", "G", "T", "R", "Y", "S", "W", "K", "M", "B", "D", "H", "V", "-"}
)
INSERTION_FLAG_LOWER = frozenset(
    {"a", "c", "g", "t", "r", "y", "s", "w", "k", "m", "b", "d", "h", "v", "="}
)
MICROARRAY_INDEL_CODES = frozenset({"I", "E", "L"})

_PAIR_TO_CODE: dict[tuple[str, str], str] = {
    ("A", "A"): "A",
    ("C", "C"): "C",
    ("G", "G"): "G",
    ("T", "T"): "T",
    ("A", "G"): "R",
    ("C", "T"): "Y",
    ("C", "G"): "S",
    ("A", "T"): "W",
    ("G", "T"): "K",
    ("A", "C"): "M",
    ("-", "A"): "B",
    ("-", "C"): "D",
    ("-", "G"): "H",
    ("-", "T"): "V",
    ("-", "-"): "-",
    ("N", "N"): "N",
}

# Canonical decoded pair (first, second): non-deletion base first for B/D/H/V so
# haplotype assembly puts deletions consistently on the second haplotype.
_CODE_TO_PAIR: dict[str, tuple[str, str]] = {
    "A": ("A", "A"),
    "C": ("C", "C"),
    "G": ("G", "G"),
    "T": ("T", "T"),
    "U": ("T", "T"),
    "R": ("A", "G"),
    "Y": ("C", "T"),
    "S": ("C", "G"),
    "W": ("A", "T"),
    "K": ("G", "T"),
    "M": ("A", "C"),
    "B": ("A", "-"),
    "D": ("C", "-"),
    "H": ("G", "-"),
    "V": ("T", "-"),
    "-": ("-", "-"),
    "=": ("-", "-"),
    "N": ("N", "N"),
}

_MODIFIER_RE = re.compile(r"\[([^=\]]+)=([^\]]*)\]")
_ANCHOR_RE = re.compile(r"^(.+):(\d+)$")
_CONTIG_POS_RE = re.compile(r"^(.+)_(\d+)$")


@dataclass(frozen=True)
class FastaHeader:
    """Parsed FASTA sequence header with GenBank-style ``[key=value]`` tags."""

    name: str
    modifiers: dict[str, str]
    modifier_values: dict[str, tuple[str, ...]] = field(default_factory=dict)


def has_insertion_flag(code: str) -> bool:
    """Return True if ``code`` carries the lowercase insertion-anchor flag (including ``=``)."""
    return code in INSERTION_FLAG_LOWER


def to_insertion_anchor(code: str) -> str:
    """Apply the lowercase insertion-anchor flag to a consensus code (``-`` -> ``=``)."""
    if code in ("-", "="):
        return "="
    upper = code.upper()
    if upper in INSERTION_FLAG_UPPER:
        return upper.lower()
    raise WGSExtractError(
        f"Cannot mark consensus FASTA character {code!r} as an insertion anchor."
    )


def strip_insertion_flag(code: str) -> str:
    """Return the uppercase (non-insertion-flagged) consensus code (``=`` -> ``-``)."""
    if code == "=":
        return "-"
    return code.upper()


def normalize_allele_char(base: str) -> str:
    """Normalize one allele base symbol (``U`` -> ``T``, ``*`` -> ``-``)."""
    upper = base.upper()
    if upper == "U":
        return "T"
    if upper == "*":
        return "-"
    return upper


def encode_consensus_pair(allele1: str, allele2: str, *, ref_base: str = "A") -> str:
    """Encode an unordered pair of single-position alleles into one consensus char.

    Any missing (``.``) or undetermined (``N``) allele produces homozygous
    unread ``N`` per the specification.
    """
    _ = ref_base
    a1 = normalize_allele_char(allele1)
    a2 = normalize_allele_char(allele2)
    if a1 not in ("A", "C", "G", "T", "-") or a2 not in ("A", "C", "G", "T", "-"):
        return "N"
    key = (a1, a2) if a1 <= a2 else (a2, a1)
    return _PAIR_TO_CODE[key]


def decode_consensus_base(code: str) -> tuple[str, str]:
    """Decode a consensus FASTA character into ``(a1, a2)``.

    For heterozygous deletions (``B/D/H/V``), returns ``(base, '-')`` so callers
    can keep non-deletion bases aligned on haplotype 1 and deletions on
    haplotype 2. Both ``-`` and ``=`` decode to ``('-', '-')``.
    """
    if code == "n":
        raise WGSExtractError(
            "Unsupported consensus FASTA character 'n'; "
            "lowercase is reserved for insertion anchors (ACGT/RYSWKM/BDHV and '=' for '-')."
        )
    upper = strip_insertion_flag(code)
    if upper in _CODE_TO_PAIR:
        return _CODE_TO_PAIR[upper]
    raise WGSExtractError(
        f"Unsupported consensus FASTA character {code!r}; "
        "expected ACGT, RYSWKM, BDHV, '-', '=', or 'N'."
    )


def align_allele_to_ref(
    ref: str, allele: str
) -> tuple[list[str], tuple[int, str] | None]:
    """Map one VCF allele onto ``len(ref)`` reference slots plus optional insert.

    Returns ``(slots, insertion)`` where ``len(slots) == len(ref)`` (each element
    is a single base or ``'-'``) and ``insertion`` is ``None`` or
    ``(anchor_offset, inserted_bases)`` with ``0 <= anchor_offset < len(ref)``
    indicating an insertion immediately after ``ref[anchor_offset]``.
    """
    ref_u = ref.upper()
    ref_len = len(ref_u)
    if allele == "*":
        return ["-"] * ref_len, None
    allele_u = allele.upper().replace("U", "T")
    if allele_u == ref_u:
        return list(ref_u), None
    allele_len = len(allele_u)
    if allele_len == ref_len:
        return list(allele_u), None

    prefix = 0
    while (
        prefix < ref_len and prefix < allele_len and ref_u[prefix] == allele_u[prefix]
    ):
        prefix += 1

    suffix = 0
    max_suffix = min(ref_len - prefix, allele_len - prefix)
    while (
        suffix < max_suffix
        and ref_u[ref_len - 1 - suffix] == allele_u[allele_len - 1 - suffix]
    ):
        suffix += 1

    if allele_len < ref_len:
        slots = list(ref_u[:prefix])
        mid = allele_u[prefix : allele_len - suffix]
        rem_ref = ref_len - prefix - suffix
        slots.extend(mid)
        slots.extend(["-"] * (rem_ref - len(mid)))
        if suffix:
            slots.extend(ref_u[ref_len - suffix :])
        return slots, None

    # Insertion (allele_len > ref_len), possibly combined with substitution.
    if prefix == 0 and suffix == ref_len:
        # Pure insertion before pos 0 has no preceding anchor inside REF;
        # keep anchor at offset 0 by treating the leading bases as sub + ins.
        suffix = 0
    rem_ref = ref_len - prefix - suffix
    mid = allele_u[prefix : allele_len - suffix]
    if rem_ref == 0:
        return list(ref_u), (prefix - 1, mid)

    slots = list(ref_u[:prefix])
    slots.extend(mid[:rem_ref])
    if suffix:
        slots.extend(ref_u[ref_len - suffix :])
    inserted = mid[rem_ref:]
    anchor = ref_len - suffix - 1
    return slots, (anchor, inserted)


def encode_insertion_pair(ins1: str, ins2: str) -> str:
    """Encode two inserted haplotype sequences into one consensus insertion contig.

    Both strings may be empty (``""``) on one haplotype for a heterozygous
    insertion. The shorter string is right-padded with ``'-'`` so base+gap
    positions encode as ``B/D/H/V``.
    """
    s1 = ins1.upper().replace("U", "T")
    s2 = ins2.upper().replace("U", "T")
    if len(s2) > len(s1):
        s1, s2 = s2, s1
    length = len(s1)
    if length == 0:
        return ""
    chars: list[str] = []
    for idx in range(length):
        b1 = s1[idx]
        b2 = s2[idx] if idx < len(s2) else "-"
        chars.append(encode_consensus_pair(b1, b2))
    return "".join(chars)


def decode_insertion_seq(ins_seq: str) -> tuple[str, str]:
    """Decode a consensus insertion contig sequence into ``(ins1, ins2)``.

    Non-gap bases are accumulated on ``ins1`` and deletions/second alleles on
    ``ins2``, matching ``encode_insertion_pair`` so ``VV`` -> ``('TT', '')``,
    ``GG`` -> ``('GG', 'GG')``, and ``KH`` -> ``('GG', 'T')``.
    """
    h1: list[str] = []
    h2: list[str] = []
    for ch in ins_seq:
        if ch in INSERTION_FLAG_LOWER or ch == "n":
            raise WGSExtractError(
                f"Insertion contig contains lowercase character {ch!r}; "
                "nested insertions inside an insertion contig are not permitted."
            )
        a1, a2 = decode_consensus_base(ch)
        if a1 == "N" or a2 == "N":
            raise WGSExtractError(
                f"Insertion contig contains undetermined base {ch!r}."
            )
        if a1 != "-":
            h1.append(a1)
        if a2 != "-":
            h2.append(a2)
    return "".join(h1), "".join(h2)


def _sanitize_modifier_value(value: str) -> str:
    """Keep GenBank ``[key=value]`` modifier values single-line and bracket-safe."""
    cleaned = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = cleaned.replace("[", "(").replace("]", ")")
    return cleaned.strip()


def _format_modifiers(modifiers: Mapping[str, str]) -> str:
    parts = [
        f"[{k}={sanitized}]"
        for k, v in modifiers.items()
        if v and (sanitized := _sanitize_modifier_value(str(v)))
    ]
    return (" " + " ".join(parts)) if parts else ""


def format_ref_header(
    chrom: str,
    length: int,
    md5: str,
    *,
    metadata: Mapping[str, str] | None = None,
) -> str:
    """Format a reference-contig header line (without trailing newline)."""
    mods: dict[str, str] = {"LN": str(length), "M5": md5}
    if metadata:
        for key, value in metadata.items():
            if key not in mods and value:
                mods[key] = str(value)
    return f">{chrom}{_format_modifiers(mods)}"


def format_insertion_header(
    chrom: str,
    pos: int,
    length: int,
    *,
    alleles: tuple[str, str] | None = None,
    anchor_alleles: tuple[str, str] | None = None,
) -> str:
    """Format an insertion-contig header line (without trailing newline).

    When ``anchor_alleles`` is given (e.g. ``('AG', 'C')`` for a heterozygous
    anchor paired with a heterozygous insertion), emits ``[anchor_alleles=...]``
    in sorted order so ``to-gvcf`` preserves exact anchor-to-insertion
    linkage. Otherwise, when ``alleles`` is given for multi-base compound-het
    insertions, adds ``[alleles=<a1>,<a2>]`` in sorted deterministic order.
    """
    mods: dict[str, str] = {"LN": str(length), "anchor": f"{chrom}:{pos}"}
    if anchor_alleles is not None:
        p1, p2 = sorted((anchor_alleles[0].upper(), anchor_alleles[1].upper()))
        mods["anchor_alleles"] = f"{p1},{p2}"
    elif alleles is not None:
        a1, a2 = sorted((alleles[0].upper(), alleles[1].upper()))
        mods["alleles"] = f"{a1},{a2}"
    return f">{chrom}_{pos}{_format_modifiers(mods)}"


def insertion_needs_allele_metadata(ins1: str, ins2: str, encoded: str) -> bool:
    """Return True if column-by-column decoding cannot uniquely recover ``{ins1, ins2}``."""
    s1 = ins1.upper().replace("U", "T")
    s2 = ins2.upper().replace("U", "T")
    if not s1 or not s2 or s1 == s2:
        return False
    d1, d2 = decode_insertion_seq(encoded)
    return sorted((d1, d2)) != sorted((s1, s2))


def parse_fasta_header(line: str) -> FastaHeader:
    """Parse a ``>`` FASTA header line into its sequence name and ``[k=v]`` tags."""
    text = line.lstrip(">").strip()
    name, _, rest = text.partition(" ")
    modifiers: dict[str, str] = {}
    grouped: dict[str, list[str]] = {}
    for m in _MODIFIER_RE.finditer(rest):
        key = m.group(1).strip()
        value = m.group(2).strip()
        modifiers[key] = value
        grouped.setdefault(key, []).append(value)
    return FastaHeader(
        name=name,
        modifiers=modifiers,
        modifier_values={k: tuple(v) for k, v in grouped.items()},
    )


def parse_insertion_anchor(
    header: FastaHeader, known_ref_contigs: set[str]
) -> tuple[str, int] | None:
    """Return ``(chrom, pos1)`` if ``header`` describes an insertion contig."""
    if anchor := header.modifiers.get("anchor"):
        if match := _ANCHOR_RE.fullmatch(anchor):
            pos = int(match.group(2))
            if pos >= 1:
                return match.group(1), pos
        raise WGSExtractError(
            f"Malformed insertion contig anchor {anchor!r} in header '>{header.name}'."
        )
    if header.name in known_ref_contigs:
        return None
    if match := _CONTIG_POS_RE.fullmatch(header.name):
        chrom, pos = match.group(1), int(match.group(2))
        if chrom in known_ref_contigs and pos >= 1:
            return chrom, pos
    return None
