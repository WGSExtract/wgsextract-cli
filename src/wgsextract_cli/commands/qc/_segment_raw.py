"""Microarray calls for ``qc segments``: autosomal SNPs on a verified build."""

from __future__ import annotations

import gzip
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from wgsextract_cli.commands.ancestry._relate_vcf import Site
from wgsextract_cli.commands.microarray.compare import _template_roots
from wgsextract_cli.core.chromosomes import autosome_lengths, chromosome_name
from wgsextract_cli.core.microarray.raw_parse import parse_raw_file
from wgsextract_cli.core.microarray.raw_vcf_export import (
    checked_sites,
    checked_source_build,
)
from wgsextract_cli.core.raw.reader import is_cfasta_path, is_hfasta_path
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import is_vcf_path

BLOCK_STEP = 100_000
# Enough for a 23andMe v5 and AncestryDNA v2 pair (about 158,000 shared SNPs),
# with three blocks in the default 6 Mb minimum segment.
MAX_AUTO_BLOCK = 2_000_000

Calls = dict[tuple[str, int], tuple[str, str]]


@dataclass(frozen=True)
class RawCalls:
    path: Path
    build: str
    evidence: str
    calls: Calls
    # Every autosomal marker position, including those without a usable call.
    markers: frozenset[tuple[str, int]]


def is_microarray(path: Path) -> bool:
    """Whether an input is a microarray file; formats this command can't read
    are refused, and a VCF without a VCF suffix is still a VCF."""
    if is_vcf_path(path):
        return False
    if (
        path.suffix.lower() in {".bam", ".cram", ".sam"}
        or is_cfasta_path(path)
        or is_hfasta_path(path)
    ):
        raise UsageError(
            f"{path}: qc segments reads VCF and microarray files, not alignments "
            "or consensus FASTA."
        )
    with path.open("rb") as source:
        head = source.read(16)
    if head[:2] == b"\x1f\x8b":
        with gzip.open(path, "rb") as stream:
            head = stream.read(16)
    return not head.startswith((b"##fileformat=VCF", b"BCF"))


def read_raw_calls(path: Path) -> RawCalls:
    roots = _template_roots(None)
    raw = parse_raw_file(path, template_roots=roots)
    try:
        build, evidence = checked_source_build(raw, None, roots)
    except UsageError as error:
        raise UsageError(
            f"{path}: neither the header nor the markers establish a genome build. "
            "Use the file as the vendor exported it."
        ) from error
    lengths = autosome_lengths(build)
    if lengths is None:
        raise UsageError(
            f"{path}: qc segments does not support build {raw.build}. "
            "Convert the file first with microarray liftover."
        )
    sites, evidence = checked_sites(raw, build, evidence, roots)
    calls: Calls = {}
    markers = set()
    for site in sites:
        if site.chrom not in lengths or site.pos < 1:
            continue
        if site.pos > lengths[site.chrom]:
            raise UsageError(
                f"{path}: marker {site.marker} lies beyond the end of chromosome "
                f"{site.chrom} on {build}; the file may use another build."
            )
        key = (site.chrom, site.pos)
        markers.add(key)
        if site.status == "ok" and len(site.gt) == 2:
            calls[key] = (site.gt[0], site.gt[1])
        elif site.status == "strand_unresolved" and site.strand == "unresolved":
            raise UsageError(
                f"{path}: this file does not establish forward-strand genotypes, so "
                "its alleles cannot be compared."
            )
    if not calls:
        raise UsageError(f"{path}: no autosomal SNP calls.")
    return RawCalls(path, build, evidence, calls, frozenset(markers))


def _palindromic(alleles: set[str]) -> bool:
    return alleles in ({"A", "T"}, {"C", "G"})


def raw_pair_sites(a: RawCalls, b: RawCalls) -> tuple[list[Site], Calls, Calls, int]:
    """Markers in both files. Allele sets that a strand error could explain are
    unknown for both people; returns their count last."""
    calls_a, calls_b = dict(a.calls), dict(b.calls)
    unresolved = 0
    for key in calls_a.keys() & calls_b.keys():
        alleles = {*calls_a[key], *calls_b[key]}
        if len(alleles) > 2 or _palindromic(alleles):
            del calls_a[key], calls_b[key]
            unresolved += 1
    shared = sorted(a.markers & b.markers, key=lambda k: (int(k[0]), k[1]))
    # Alleles come from the two files; no reference base is implied.
    return (
        [Site(chrom, pos, "N", "N", None) for chrom, pos in shared],
        calls_a,
        calls_b,
        unresolved,
    )


def raw_panel_calls(raw: RawCalls, sites: list[Site]) -> tuple[Calls, int]:
    """Calls keyed by the panel's contig names, limited to its two alleles.
    A palindromic SNP cannot reveal a strand error, so it stays unknown."""
    calls: Calls = {}
    unresolved = 0
    for site in sites:
        call = raw.calls.get((chromosome_name(site.contig, prefixed=False), site.pos))
        if call is None:
            continue
        alleles = {site.ref, site.alt}
        if _palindromic(alleles) or not set(call) <= alleles:
            unresolved += 1
            continue
        calls[site.contig, site.pos] = call
    return calls, unresolved


def varies(a: tuple[str, str], b: tuple[str, str]) -> bool:
    """Whether a pair shows both alleles of a SNP. Two people homozygous for the
    same allele say little about sharing: at many microarray markers nearly
    everyone is, and without this the unrelated GIAB parents HG003 and HG004
    share a false 108 cM on 23andMe v5 markers."""
    return len({*a, *b}) > 1


def check_shared_calls(calls_a: Calls, calls_b: Calls) -> None:
    """Refuse a pair with nothing to compare: its report of no segments would
    look like a finding, whatever the block size."""
    if calls_a.keys().isdisjoint(calls_b.keys()):
        raise UsageError(
            "The two inputs share no called autosomal SNPs, so they cannot be compared."
        )


def block_size_for(calls_a: Calls, calls_b: Calls, matches: int, ceiling: int) -> int:
    """The narrowest block that typically holds ``matches`` heterozygous calls
    per person. That is what is left to vary where both copies are shared, and,
    unlike the pair's varying SNPs, doesn't depend on how much they share."""
    called = calls_a.keys() & calls_b.keys()
    heterozygous = [
        key for calls in (calls_a, calls_b) for key in called if len({*calls[key]}) > 1
    ]
    typical = 0.0
    if heterozygous:
        for size in range(BLOCK_STEP, ceiling + 1, BLOCK_STEP):
            bins = Counter((c, (pos - 1) // size) for c, pos in heterozygous)
            typical = median(bins.values()) / 2
            if typical >= matches:
                return size
    raise UsageError(
        f"Too few shared SNPs to find segments: {len(called)} are called in both "
        f"inputs, with typically {typical:g} heterozygous per person in a "
        f"{ceiling / 1e6:g} Mb block, where {matches} are needed. Lower "
        "--hard-match-snps or set --block-size to accept weaker evidence."
    )
