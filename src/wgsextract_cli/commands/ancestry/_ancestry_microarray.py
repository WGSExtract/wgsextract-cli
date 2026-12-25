"""Ancestral Roots genotypes from microarray raw data (23andMe, AncestryDNA,
FTDNA, MyHeritage...): the chip's calls at reference sites, with known
reverse-strand calls corrected and strand-ambiguous sites dropped."""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

from typing import TYPE_CHECKING

import numpy as np

from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
from wgsextract_cli.commands.microarray.compare import _template_roots
from wgsextract_cli.core import ancestry, ancestry_reference
from wgsextract_cli.core.microarray.raw_parse import (
    COMPLEMENT,
    SNV_BASES,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError

from ._ancestry_raw_build import select_raw_build

if TYPE_CHECKING:
    from .admixture import Genotypes

_AUTOSOMES = frozenset(str(c) for c in range(1, 23))


def microarray_genotypes(
    params: AncestryAdmixtureParams,
    reference: ancestry_reference.SiteReference,
) -> tuple[Genotypes, str, str | None]:
    from .admixture import Genotypes, _given_build, _index

    path = expand_path(params.input)
    raw = parse_raw_file(
        path, template_roots=_template_roots(str(reference.path.parent.parent))
    )
    selected = select_raw_build(raw, _given_build(params))
    calls = [
        (rsid, chrom, pos, gt)
        for rsid, _, chrom, pos, allele in raw.rows
        if chrom in _AUTOSOMES
        and len(gt := normalize_genotype(allele)[0]) == 2
        and set(gt) <= SNV_BASES
    ]
    if not calls:
        raise WGSExtractError(f"{raw.filename} has no autosomal genotype calls.")

    best: tuple[int, Genotypes, int] | None = None
    for build in (selected,) if selected else ("hg19", "hg38"):
        sites = reference.sites(build)
        lookup = _index(
            ((str(c), int(p)), i)
            for i, (c, p) in enumerate(zip(sites.chrom, sites.pos, strict=True))
        )
        quirks = (
            raw.strand_quirks if build == "hg19" and not raw.detection.ambiguous else {}
        )
        dosages: dict[int, int] = {}
        ambiguous: set[int] = set()
        for rsid, chrom, pos, gt in calls:
            genotype = normalize_strand_for_ref(gt, quirks.get((rsid, chrom, pos)))
            for i in lookup.get((chrom, pos), ()):
                ref, alt = sites.ref[i], sites.alt[i]
                if not set(genotype) <= {ref, alt}:
                    continue
                # The quirk catalogue cannot establish strand for palindromic
                # pairs. Drop the whole site; keeping only heterozygotes biases
                # the fit toward populations with intermediate allele frequencies.
                if ref.translate(COMPLEMENT) == alt:
                    ambiguous.add(i)
                else:
                    dosages[i] = genotype.count(alt)
        if best is not None and len(dosages) <= best[0]:
            continue
        order = sorted(dosages)
        genotypes = Genotypes(
            rows=sites.index[order],
            likelihoods=ancestry.hard_call_likelihoods(
                np.array([dosages[i] for i in order], dtype=np.int64)
            ),
            build=build,
            method=f"microarray genotype calls ({len(calls):,} autosomal markers, positions on {ancestry_reference.BUILDS[build]})",
            sites_available=len(sites.pos),
        )
        best = (len(dosages), genotypes, len(ambiguous))
    assert best is not None
    _, genotypes, masked = best
    if masked:
        warn(
            "ancestry_raw_strand_ambiguous",
            f"Skipped {masked:,} A/T or C/G ancestry sites whose "
            "strand cannot be verified from the microarray calls.",
        )
    return genotypes, path, None
