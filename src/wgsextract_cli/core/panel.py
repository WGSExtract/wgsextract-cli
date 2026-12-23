"""Bundled gene annotations, and ``health panel bed``'s padded, merged target BED.

Gene spans, HGNC IDs and coding lengths come from the bundled NCBI RefSeq
annotations (assets/panel/genes_<build>.tsv.gz, made by
scripts/build_panel_annotations.py); nothing is fetched at run time.
"""

from __future__ import annotations

import difflib
import gzip
import io
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from importlib import resources
from pathlib import Path
from sys import intern

from wgsextract_cli.core._reference_memory import large_reference_cache
from wgsextract_cli.core.builds import build_from_chr1_length, display_build
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.panel_presets import PRESETS, preset_genes
from wgsextract_cli.core.utils import UsageError

BUILDS = ("hg38", "t2t", "hg19")
# ONT: adaptive sampling enriches best below about 5% of the genome.
WARN_FRACTION = 0.05
RECOMMENDED_FRACTION = 0.01


@dataclass(frozen=True, slots=True)
class Locus:
    chrom: str
    start: int  # 0-based
    end: int  # exclusive
    symbol: str


@dataclass(frozen=True, slots=True)
class Gene:
    """A gene's identifiers and the coding length of one chosen transcript
    (none for noncoding genes and pseudogenes)."""

    symbol: str
    gene_id: str  # NCBI Gene
    hgnc_id: str  # "HGNC:613", or "" when NCBI gives none
    biotype: str
    cds_bp: int | None
    cds_transcript: str
    cds_basis: str  # mane_select, refseq_select, longest, or ""


@dataclass(frozen=True)
class Annotations:
    build: str
    source: str
    contigs: Mapping[str, int]
    loci: Mapping[str, tuple[Locus, ...]]  # by upper-case symbol
    aliases: Mapping[str, tuple[str, ...]]  # upper-case synonym -> symbols
    genes: Mapping[str, Gene]  # by upper-case symbol
    hgnc: Mapping[str, str]  # "HGNC:613" -> upper-case symbol


# A symbol with rows on X and Y (pseudoautosomal) keeps its best-annotated row.
_BASIS_RANK = {"mane_select": 0, "refseq_select": 1, "longest": 2}


@large_reference_cache
@cache
def load_annotations(build: str) -> Annotations:
    if build not in BUILDS:
        supported = ", ".join(display_build(b) or b for b in BUILDS)
        shown = display_build(build) or build
        raise UsageError(
            f"Gene panel annotations are not available for build {shown!r}; "
            f"supported builds: {supported}."
        )
    resource = resources.files("wgsextract_cli").joinpath(
        f"assets/panel/genes_{build}.tsv.gz"
    )
    contigs: dict[str, int] = {}
    loci: dict[str, list[Locus]] = {}
    aliases: dict[str, set[str]] = {}
    genes: dict[str, Gene] = {}
    hgnc: dict[str, str] = {}
    source = ""
    columns: list[str] = []
    indexes: dict[str, int] = {}
    with gzip.open(io.BytesIO(resource.read_bytes()), "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#contig\t"):
                _, name, length = line.split("\t")
                contigs[name] = int(length)
            elif line.startswith("# Genes"):
                # "... annotation GCF_000001405.40-RS_2025_08 (...)"
                source = f"NCBI RefSeq {line.split('annotation ', 1)[1].split()[0]}"
            elif line.startswith("chrom\t"):
                columns = line.rstrip("\n").split("\t")
                indexes = {name: index for index, name in enumerate(columns)}
            elif not line.startswith("#"):
                row = line.rstrip("\n").split("\t")
                if len(row) != len(columns):
                    # Retain strict row-width validation without a dict per gene.
                    dict(zip(columns, row, strict=True))
                symbol = row[indexes["symbol"]]
                key = symbol if symbol.isupper() else symbol.upper()
                locus = Locus(
                    intern(row[indexes["chrom"]]),
                    int(row[indexes["start"]]),
                    int(row[indexes["end"]]),
                    symbol,
                )
                loci.setdefault(key, []).append(locus)
                for alias in filter(None, row[indexes["synonyms"]].split(",")):
                    aliases.setdefault(alias.upper(), set()).add(symbol)
                gene = Gene(
                    symbol,
                    row[indexes["gene_id"]],
                    row[indexes["hgnc_id"]],
                    intern(row[indexes["biotype"]]),
                    int(row[indexes["cds_bp"]]) if row[indexes["cds_bp"]] else None,
                    row[indexes["cds_transcript"]],
                    intern(row[indexes["cds_basis"]]),
                )
                known = genes.get(key)
                if known is None or _BASIS_RANK.get(
                    gene.cds_basis, 3
                ) < _BASIS_RANK.get(known.cds_basis, 3):
                    genes[key] = gene
                if gene.hgnc_id:
                    hgnc.setdefault(gene.hgnc_id, key)
    return Annotations(
        build,
        source,
        contigs,
        {k: tuple(v) for k, v in loci.items()},
        {k: tuple(sorted(v)) for k, v in aliases.items() if k not in loci},
        genes,
        hgnc,
    )


@dataclass
class Resolution:
    loci: list[Locus] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)  # given -> symbol


@dataclass(frozen=True)
class GeneMatch:
    """How one given gene name resolved: to a symbol (directly, as an HGNC ID
    or as a unique alias), or not at all."""

    given: str
    symbol: str | None  # upper-case key into Annotations.loci
    via: str  # symbol, hgnc, alias, ambiguous or unknown
    candidates: tuple[str, ...] = ()  # an ambiguous alias's genes
    suggestions: tuple[str, ...] = ()  # close symbols of an unknown name


def match_gene(name: str, notes: Annotations, *, suggest: bool = True) -> GeneMatch:
    key = name.upper()
    if key in notes.loci:
        return GeneMatch(name, key, "symbol")
    if key.startswith("HGNC:"):
        symbol = notes.hgnc.get(key)
        return GeneMatch(name, symbol, "hgnc" if symbol else "unknown")
    candidates = notes.aliases.get(key, ())
    if len(candidates) == 1:
        return GeneMatch(name, candidates[0].upper(), "alias")
    if candidates:
        return GeneMatch(name, None, "ambiguous", candidates)
    if not suggest:
        return GeneMatch(name, None, "unknown")
    close = difflib.get_close_matches(key, notes.loci, n=3, cutoff=0.8)
    close += sorted(s for s in notes.loci if s.startswith(key + "-"))[:5]
    return GeneMatch(
        name,
        None,
        "unknown",
        suggestions=tuple(notes.loci[c][0].symbol for c in close),
    )


def match_problem(match: GeneMatch, notes: Annotations) -> str:
    """Why an unresolved name didn't resolve, for messages."""
    if match.via == "ambiguous":
        return (
            f"{match.given}: an alias of several genes "
            f"({', '.join(match.candidates)}); give the symbol"
        )
    hint = (
        f" (did you mean {', '.join(match.suggestions)}?)" if match.suggestions else ""
    )
    return f"{match.given}: not a gene in {notes.source}{hint}"


def resolve_genes(names: Iterable[str], notes: Annotations) -> Resolution:
    """Symbols (any case), HGNC IDs or unique aliases to loci; one error lists
    every name that is unknown or an alias of several genes."""
    found = Resolution()
    problems: list[str] = []
    seen: set[str] = set()
    for name in names:
        match = match_gene(name, notes)
        if match.symbol is None:
            problems.append(match_problem(match, notes))
            continue
        if match.via == "alias":
            found.aliases[name] = notes.loci[match.symbol][0].symbol
        if match.symbol not in seen:
            seen.add(match.symbol)
            found.loci.extend(notes.loci[match.symbol])
    if problems:
        raise UsageError("Unknown genes:\n  " + "\n  ".join(problems))
    return found


def span_locus(name: str, first: str, last: str, notes: Annotations) -> Locus:
    """One locus from the start of ``first`` to the end of ``last``."""
    a, b = (resolve_genes([gene], notes).loci for gene in (first, last))
    chrom = a[0].chrom
    if {locus.chrom for locus in a + b} != {chrom}:
        raise UsageError(f"{name}: {first} and {last} are on different contigs.")
    return Locus(chrom, min(x.start for x in a), max(x.end for x in b), name)


def read_gene_file(path: Path) -> list[str]:
    """Symbols separated by newlines, commas or white space; # starts a comment."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeError as exc:
        raise UsageError(f"--gene-file {path}: expected UTF-8 text.") from exc
    except OSError as exc:
        raise UsageError(f"Cannot read --gene-file {path}: {exc}") from exc
    return split_gene_names(line.split("#", 1)[0] for line in text.splitlines())


def split_gene_names(values: Iterable[str]) -> list[str]:
    return [word for value in values for word in value.replace(",", " ").split()]


def reference_contigs(
    fai_lengths: Mapping[str, int], notes: Annotations
) -> tuple[dict[str, str], list[str]]:
    """Map the annotation's chrN names to the reference's (chr1 or 1, chrM or
    MT); return the map and the contigs whose lengths differ."""
    names: dict[str, str] = {}
    differ: list[str] = []
    for chrom, length in notes.contigs.items():
        match = match_chromosome_name(chrom, fai_lengths)
        if match is None:
            continue
        names[chrom] = match
        if fai_lengths[match] != length:
            differ.append(chrom)
    return names, differ


def build_from_contig_lengths(lengths: dict[str, int]) -> str | None:
    if build := build_from_chr1_length(lengths):
        return build
    if not lengths:
        return None
    # A chromosome slice may have no chr1. Mitochondrial length alone
    # doesn't distinguish the assemblies.
    matches = []
    for candidate in BUILDS:
        names, differ = reference_contigs(lengths, load_annotations(candidate))
        if names.keys() - {"chrM"} and not set(differ) - {"chrM"}:
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class Target:
    chrom: str
    start: int
    end: int
    names: tuple[str, ...]


def build_targets(
    loci: Sequence[Locus], pad: int, lengths: Mapping[str, int]
) -> list[Target]:
    """Pad each locus, clip it to its contig and merge overlapping or touching
    ones, in the contigs' order."""
    order = {name: i for i, name in enumerate(lengths)}
    padded = sorted(
        (
            (
                order[x.chrom],
                max(0, x.start - pad),
                min(lengths[x.chrom], x.end + pad),
                x,
            )
            for x in loci
        ),
        key=lambda item: (item[0], item[1], item[2]),
    )
    merged: list[Target] = []
    for _, start, end, locus in padded:
        last = merged[-1] if merged else None
        if last and last.chrom == locus.chrom and start <= last.end:
            names = last.names + (() if locus.symbol in last.names else (locus.symbol,))
            merged[-1] = Target(last.chrom, last.start, max(last.end, end), names)
        else:
            merged.append(Target(locus.chrom, start, end, (locus.symbol,)))
    return merged


def bed_text(targets: Iterable[Target], names: Mapping[str, str]) -> str:
    """BED4 (no strand, so MinKNOW accepts reads of both strands)."""
    return "".join(
        f"{names.get(t.chrom, t.chrom)}\t{t.start}\t{t.end}\t{','.join(t.names)}\n"
        for t in targets
    )


def exact_targets(loci: Iterable[Locus], contigs: Mapping[str, int]) -> list[Target]:
    order = {chrom: i for i, chrom in enumerate(contigs)}
    return [
        Target(x.chrom, x.start, x.end, (x.symbol,))
        for x in sorted(
            set(loci), key=lambda x: (order[x.chrom], x.start, x.end, x.symbol)
        )
    ]


def known_presets() -> tuple[str, ...]:
    return tuple(PRESETS)


def preset_loci(name: str, notes: Annotations) -> list[Locus]:
    preset = PRESETS[name]
    loci = resolve_genes(preset_genes(preset), notes).loci
    loci += [span_locus(s.name, s.first, s.last, notes) for s in preset.spans]
    return loci
