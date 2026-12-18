"""Build a genome-wide microarray target from the chip templates.

A microarray kit is genotyped at its chip's positions. The templates the
reference library ships (``data get bootstrap``), plus the few the CLI ships, list
every chip's markers on its native build (GRCh37, but NCBI36 for FTDNA's
Affymetrix list and 23andMe v2 and GRCh38 for the FTDNA Y lists and SelfDecode),
lifted to GRCh37 with the bootstrap's Ensembl chains, so their union is the
genome-wide target; for GRCh38 its positions are lifted with Ensembl's
GRCh37_to_GRCh38 chain, except chrM: GRCh37's MT and hg38's chrM are both the
rCRS. The result is saved in the library as
``microarray/All_SNPs_<build>_ref.tab.gz`` and rebuilt when it was built by an
older version of this builder, or its template bodies, corrections or chains
change. The adjacent inputs sidecar records content identities for those resources.
"""

import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from functools import cache, lru_cache
from pathlib import Path

from pyliftover import LiftOver

from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.liftover_chains import (
    GRCH37_TO_GRCH38_CHAIN,
    GRCH37_TO_NCBI36_CHAIN,
    GRCH38_TO_GRCH37_CHAIN,
    MISSING_CHAIN_HINT,
    NCBI36_TO_GRCH37_CHAIN,
    ChainSource,
)
from wgsextract_cli.core.microarray.templates import (
    _chrom_for_liftover,
    _resolve_templates_roots,
    _select_template_root,
    get_template_format,
    lift_to_grch37,
    template_rows,
)
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.utils import WGSExtractError

# The pinned bootstrap chains the target builder uses (core/liftover_chains.py).
HG18_TO_HG19_CHAIN = NCBI36_TO_GRCH37_CHAIN
HG19_TO_HG18_CHAIN = GRCH37_TO_NCBI36_CHAIN
HG19_TO_HG38_CHAIN = GRCH37_TO_GRCH38_CHAIN
HG38_TO_HG19_CHAIN = GRCH38_TO_GRCH37_CHAIN
# The chain lifting a template's build to GRCh37.
_CHAINS_TO_GRCH37 = {"NCBI36": HG18_TO_HG19_CHAIN, "GRCh38": HG38_TO_HG19_CHAIN}
# Bump when the builder's output changes, so libraries rebuild their target.
# 6 updates CombinedKit v5's target union for merged 23andMe_V4 (v4a-c) and
# FTDNA_V2 (v2a-d) alongside frozen v3 templates; the public CombinedKit v5
# name stays unchanged.
TARGET_VERSION = 6
_VERSION_LINE = f"##wgsextract_microarray_target_version={TARGET_VERSION}\n"
# In order of precedence for a position's ID.
_FORMATS = [
    "23andMe_V2",
    "23andMe_V3",
    "23andMe_V35",
    "23andMe_V4",
    "23andMe_V4_v3",
    "23andMe_V5",
    "23andMe_SNPs_API",
    "Ancestry_V1",
    "Ancestry_V2",
    "FTDNA_V2",
    "FTDNA_V2_v3",
    "FTDNA_V3",
    "LDNA_V1",
    "LDNA_V2",
    "MyHeritage_V1",
    "MyHeritage_V2",
    "Nucleus_V1",
    "FTDNA_V1_Affy",
]
_FORMATS += [
    "Ancestry_V2ab",
    "Ancestry_V2cd",
    "Ancestry_V2e",
    "FTDNA_V4",
    "FTDNA_V2Y",
    "FTDNA_V3Y",
    "FTDNA_V4Y",
    "MyHeritage_V3",
    "TellMeGen_V1",
    "Genera_V1",
    "MTHFR_V1",
    "meuDNA_V1",
    "meuDNA_V2",
    "SelfDecode_V1",
]
# The pinned CHM13 v2 site map covers exactly these templates' markers: add a
# template after this only together with a rebuilt map.
CHM13_V2_FORMATS = tuple(_FORMATS)


def genome_wide_target_path(reflib_dir: str, build: str) -> str:
    """The bootstrap's chr-named all-sites target for ``build`` (#2609)."""
    from wgsextract_cli.core.microarray.all_sites import all_sites_path

    return str(all_sites_path(reflib_dir, build))


def _template_paths(
    roots: list[str], formats: Sequence[str] = ()
) -> Iterator[tuple[str, str | None, list[str]]]:
    """(format, the build of its positions when not GRCh37, body paths) of each
    template found (of formats, by default every chip's), from the first usable
    root holding all of its parts."""
    for name in formats or _FORMATS:
        fmt = get_template_format(name)
        if not fmt:
            continue
        selected = _select_template_root(roots, name, fmt)
        if selected is not None:
            yield name, fmt.get("build"), selected[1]


def collect_template_markers(
    template_roots: Sequence[str | None],
    chains: Mapping[str, str] | None = None,
    formats: Sequence[str] = (),
) -> dict[tuple[str, int], str]:
    """The union of the chip templates' markers on GRCh37: {(chrNN, pos): ID}.

    A template on another build (NCBI36, GRCh38) is included only when chains
    gives that build's chain to GRCh37."""
    roots = _resolve_templates_roots(list(template_roots))
    markers: dict[tuple[str, int], str] = {}
    lifters: dict[str, LiftOver] = {}
    canonical_chrom = lru_cache(maxsize=64)(_chrom_for_liftover)
    for name, build, paths in _template_paths(roots, formats):
        lifter = None
        if build:
            if not chains or build not in chains:
                continue
            if build not in lifters:
                lifters[build] = LiftOver(chains[build])
            lifter = lifters[build]
        for path in paths:
            for rsid, chrom, pos in template_rows(name, path):
                if lifter:
                    lifted = lift_to_grch37(lifter, chrom, pos, build)
                    if not lifted:
                        continue
                    chrom, pos, _inverted = lifted
                if pos.isdigit() and chrom:
                    position = int(pos)
                    site = (canonical_chrom(chrom), position)
                    if position > 0 and markers.get(site, ".") == ".":
                        markers[site] = rsid
    # A site only tellmeGen's "." names gets an ID of its own, so the sites
    # aren't one marker to readers matching by ID.
    for site, rsid in markers.items():
        if rsid == ".":
            markers[site] = f"{site[0]}_{site[1]}"
    return markers


def ncbi36_chain(reflib_dir: str, search: Sequence[str] = ()) -> str:
    """The bootstrap's NCBI36_to_GRCh37 chain from search or the library."""
    return _chain(reflib_dir, HG18_TO_HG19_CHAIN, search)


def chain_to_grch37(reflib_dir: str, build: str, search: Sequence[str] = ()) -> str:
    """The bootstrap's chain from a template's build (NCBI36 or GRCh38) to
    GRCh37, from search or the library; refused with the bootstrap hint when
    it's missing."""
    if build not in _CHAINS_TO_GRCH37:
        raise WGSExtractError(f"No chain from {build} to GRCh37 for the chip markers.")
    return _chain(reflib_dir, _CHAINS_TO_GRCH37[build], search)


def lifted_chain(
    reflib_dir: str | None, build: str, search: Sequence[str] = ()
) -> str | None:
    """The bootstrap's chain from build to GRCh37, or None (warned) to match
    its markers by ID instead."""
    if not reflib_dir:
        return None
    try:
        return chain_to_grch37(reflib_dir, build, search)
    except WGSExtractError as e:
        logging.warning(str(e))
        return None


def output_chain_key(build: str) -> str:
    """A vendor output's recorded-input key for its template's chain;
    "ncbi36_chain" keeps earlier NCBI36 outputs comparable."""
    return "ncbi36_chain" if build == "NCBI36" else f"{build}_chain"


def hg19_to_hg38_chain(reflib_dir: str, search: Sequence[str] = ()) -> str:
    """The bootstrap's GRCh37_to_GRCh38 chain from search or the library."""
    return _chain(reflib_dir, HG19_TO_HG38_CHAIN, search)


def download_chain(source: ChainSource, dest: str) -> bool:
    """Chains are never downloaded: they ship with the reference bootstrap."""
    raise WGSExtractError(
        f"The liftOver chain {source.name} is not in the reference library. "
        f"{MISSING_CHAIN_HINT}"
    )


def installed_chain_candidates(
    source: ChainSource, directories: Iterable[str | Path]
) -> Iterator[Path]:
    """Existing chain copies in search order, without reading their bytes."""
    for directory in directories:
        for sub in ("", *DOWNLOAD_DIRS, "microarray"):
            for filename in source.all_names():
                path = Path(directory, sub, filename)
                if read_scope.may_follow(path) and path.is_file():
                    yield path


def installed_chain_copy(
    source: ChainSource, directories: Iterable[str | Path]
) -> Path | None:
    """The first copy of source in directories, or their downloads/, ref/ and
    microarray/ subdirectories (as ReferenceLibrary finds them), with its
    pinned SHA-256, else the first copy by that name (warned): a different
    chain places markers elsewhere, so a pinned copy later in the search order
    wins. Offline planning and guarded runs skip copies they cannot read."""
    guarded = online_only.guards_reference_reads()
    copies = [
        path
        for path in installed_chain_candidates(source, directories)
        if online_only.may_read(path)
        and not (guarded and execution_context.is_unapproved_online_only(path))
    ]
    for path in copies:
        stat = path.stat()
        expected = source.expected_sha256_for(path.name)
        if _chain_sha256(str(path), stat.st_size, stat.st_mtime_ns) == expected:
            return path
    if copies:
        _warn_unpinned_chain(str(copies[0]), source.name)
        return copies[0]
    return None


@lru_cache(maxsize=32)
def _chain_sha256(path: str, _size: int, _mtime_ns: int) -> str:
    return online_only.reference_sha256(Path(path))


@cache
def _warn_unpinned_chain(path: str, name: str) -> None:
    logging.warning(
        f"{path} is not the reference bootstrap's {name} (its SHA-256 differs) "
        "and no pinned copy was found; using it anyway. Run 'wgsextract data get "
        "bootstrap' to restore it if chip markers land in the wrong place."
    )


def _installed_chain(
    reflib_dir: str,
    source: ChainSource,
    search: Sequence[str] = (),
) -> str | None:
    found = installed_chain_copy(source, (*search, reflib_dir))
    return str(found) if found else None


def _chain(reflib_dir: str, source: ChainSource, search: Sequence[str] = ()) -> str:
    found = _installed_chain(reflib_dir, source, search)
    if found:
        return found
    chain = str(Path(reflib_dir, source.name))
    if not read_scope.may_follow(chain):
        raise WGSExtractError(f"LiftOver chain {chain} is outside the allowed folders.")
    context = execution_context.current()
    if context.cli_run:
        online_only.refuse_cli_reference_reads((chain,))
    elif context.server_job and execution_context.is_unapproved_online_only(chain):
        raise OnlineOnlyError(chain)
    if not Path(chain).is_file():
        download_chain(source, chain)
    return chain
