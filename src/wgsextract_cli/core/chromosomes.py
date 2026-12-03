"""Chromosome spelling and aliases, independent of file format."""

from collections.abc import Collection, Iterable, Sequence

MITOCHONDRIAL_ALIASES = ("chrM", "MT", "chrMT", "M")
_VENDOR_CHROMS = {"23": "X", "24": "Y", "25": "X", "26": "MT", "XY": "X"}
_AADR_CHROMS = {"23": "X", "24": "Y", "90": "MT"}


def has_chr_prefix(name: str, *, ignore_case: bool = False) -> bool:
    return (name[:3].lower() if ignore_case else name[:3]) == "chr"


def strip_chr_prefix(name: str, *, ignore_case: bool = False) -> str:
    return name[3:] if has_chr_prefix(name, ignore_case=ignore_case) else name


def toggle_chr_prefix(name: str) -> str:
    """Swap prefixed and bare spelling without changing the suffix."""
    return strip_chr_prefix(name) if has_chr_prefix(name) else f"chr{name}"


def chromosome_name(name: str, *, prefixed: bool, ignore_case: bool = False) -> str:
    """Spell a name as chrN or N, using chrM or MT for mitochondria."""
    bare = strip_chr_prefix(name, ignore_case=ignore_case)
    if (bare.upper() if ignore_case else bare) in ("M", "MT"):
        return "chrM" if prefixed else "MT"
    return f"chr{bare}" if prefixed else bare


def vendor_chrom(name: str) -> str:
    """AncestryDNA's numbered contigs and FTDNA's XY (the PAR on X)."""
    return _VENDOR_CHROMS.get(name, name)


def aadr_chrom(name: str) -> str:
    """AADR has its own numeric scheme, notably 90 for mitochondria."""
    bare = chromosome_name(name, prefixed=False)
    return _AADR_CHROMS.get(bare, bare)


def chromosome_aliases(chrom: str) -> tuple[str, ...]:
    """The exact name first, then aliases, including for nonprimary contigs."""
    if not chrom:
        return ()
    bare = strip_chr_prefix(chrom, ignore_case=True)
    aliases: tuple[str, ...]
    if bare.upper() in ("M", "MT"):
        aliases = MITOCHONDRIAL_ALIASES
    else:
        aliases = (bare, f"chr{bare}", f"CHR{bare}")
    return tuple(dict.fromkeys((chrom, *aliases)))


def match_chromosome_name(target: str, available: Iterable[str]) -> str | None:
    """Return the first spelling of ``target`` present in ``available``."""
    names = available if isinstance(available, Collection) else set(available)
    return next((alias for alias in chromosome_aliases(target) if alias in names), None)


def chromosome_rename_mapping(
    source_chroms: Sequence[str], target_chroms: Sequence[str]
) -> list[tuple[str, str]]:
    """Build bcftools --rename-chrs mappings from source names to target names."""
    targets = set(target_chroms)
    return [
        (source, matched_target)
        for source in source_chroms
        if source not in targets
        and (matched_target := match_chromosome_name(source, targets))
    ]
