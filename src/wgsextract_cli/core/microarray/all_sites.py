"""The prebuilt all-sites microarray targets reference bootstrap v1 ships (#2609).

Each lists every chip template's markers on one source build the generator
calls on (GRCh37, GRCh38, CHM13 v2.0), in both chromosome spellings, in the
microarray target format (``scripts/build_all_sites.py`` builds them before a
release). Nothing is built or lifted at an install site.
"""

from __future__ import annotations

from pathlib import Path

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.utils import UsageError

ALL_SITES_DIR = ("microarray", "all_sites")
# canonical_build() key -> the tag a file name carries.
BUILD_TAGS = {"hg19": "GRCh37", "hg38": "GRCh38", "t2t": "CHM13v2"}


def all_sites_name(build_tag: str, prefixed: bool) -> str:
    """``All_SNPs_<build>_<chr|num>.tab.gz``."""
    return f"All_SNPs_{build_tag}_{'chr' if prefixed else 'num'}.tab.gz"


def fasta_uses_chr_names(fasta: str | None) -> bool:
    """Whether ``fasta``'s index names chromosomes ``chr1``... (default yes)."""
    if not fasta:
        return True
    fai = Path(f"{fasta}.fai")
    if not (read_scope.may_follow(fai) and fai.is_file()):
        return True
    with fai.open(encoding="utf-8", errors="replace") as index:
        for line in index:
            name = line.split("\t", 1)[0]
            if name in {"1", "X", "MT"}:
                return False
            if name in {"chr1", "chrX", "chrM"}:
                return True
    return True


def all_sites_path(library: str, build: str, prefixed: bool = True) -> Path:
    """Where bootstrap v1 puts ``build``'s all-sites target (``build`` any
    spelling canonical_build knows; GRCh37 if unknown)."""
    tag = BUILD_TAGS.get(canonical_build(build) or "", "GRCh37")
    return Path(library, *ALL_SITES_DIR, all_sites_name(tag, prefixed))


def all_sites_target(
    library: str | None,
    build: str | None,
    fasta: str | None,
    *,
    prefixed: bool | None = None,
) -> str:
    """The bootstrap's all-sites target for ``build`` named as ``fasta`` names
    its chromosomes (or as ``prefixed`` says); refused when the build is not
    one the generator calls on or the library lacks bootstrap v1."""
    from wgsextract_cli.core.ref_library.processing import require_bootstrap_major

    tag = BUILD_TAGS.get(canonical_build(build) or "")
    if tag is None:
        raise UsageError(
            f"Microarray files are generated from GRCh37, GRCh38 or T2T CHM13 v2.0 "
            f"input; this input is on {build or 'an unrecognised build'}. Realign "
            "it to one of those builds."
        )
    require_bootstrap_major(library, "Microarray generation")
    assert library is not None
    if prefixed is None:
        prefixed = fasta_uses_chr_names(fasta)
    path = Path(library, *ALL_SITES_DIR, all_sites_name(tag, prefixed))
    if not (read_scope.may_follow(path) and path.is_file()):
        raise UsageError(
            f"The reference library has no {path.name}. Run 'wgsextract data get "
            "bootstrap' (Reference page) to install or update it."
        )
    return str(path)
