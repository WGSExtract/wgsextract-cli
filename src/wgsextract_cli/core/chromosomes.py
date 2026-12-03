"""Chromosome spelling and aliases, independent of file format."""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence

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


def chromosome_aliases(
    chrom: str, *, ignore_prefix_case: bool = False
) -> tuple[str, ...]:
    """The exact name first, then aliases, including for nonprimary contigs."""
    if not chrom:
        return ()
    bare = strip_chr_prefix(chrom, ignore_case=ignore_prefix_case)
    if bare.upper() in ("M", "MT"):
        # chrM may be hg19's non-rCRS sequence. Prefer MT spellings over
        # substituting chrM, and keep a literal lowercase suffix when present.
        preferred: tuple[str, ...]
        if bare != bare.upper():
            preferred = (bare, f"chr{bare}")
        elif bare == chrom:
            preferred = ("MT", "chrMT")
        else:
            preferred = ("MT",)
        return tuple(
            dict.fromkeys(
                (chrom, *preferred, *MITOCHONDRIAL_ALIASES, bare, f"chr{bare}")
            )
        )
    return tuple(dict.fromkeys((chrom, bare, f"chr{bare}")))


def match_chromosome_name(target: str, available: Iterable[str]) -> str | None:
    """Return the first spelling of ``target`` present in ``available``."""
    names = available if isinstance(available, Collection) else set(available)
    return next(
        (
            alias
            for alias in chromosome_aliases(target, ignore_prefix_case=True)
            if alias in names
        ),
        None,
    )


def chromosome_rename_mapping(
    source_chroms: Sequence[str],
    target_chroms: Sequence[str],
    *,
    source_lengths: Mapping[str, int] | None = None,
    target_lengths: Mapping[str, int] | None = None,
) -> list[tuple[str, str]]:
    """Reserve exact names, then pair aliases by length and spelling."""
    targets = set(target_chroms)
    unclaimed = targets.difference(source_chroms)
    choices: dict[str, list[str]] = {}
    for source in source_chroms:
        if source in targets:
            continue
        aliases = [
            alias
            for alias in chromosome_aliases(source, ignore_prefix_case=True)
            if alias in targets
        ]
        if not aliases:
            continue
        available = [alias for alias in aliases if alias in unclaimed] or aliases
        size = source_lengths.get(source) if source_lengths is not None else None
        if size is not None and target_lengths is not None:
            matching_lengths = [
                alias for alias in available if target_lengths.get(alias) == size
            ]
            available = matching_lengths or available
        choices[source] = available

    demand = Counter(alias for aliases in choices.values() for alias in aliases)
    preferred = {
        source: spelling
        for source, aliases in choices.items()
        if (spelling := toggle_chr_prefix(source)) in aliases and demand[spelling] > 1
    }

    mapping = {}
    for source in sorted(
        choices, key=lambda s: (len(choices[s]), s not in preferred, s)
    ):
        aliases = choices[source]
        preferred_spelling = preferred.get(source)
        if preferred_spelling is not None and preferred_spelling in unclaimed:
            match = preferred_spelling
        else:
            # Keep a collision visible to callers when no assignment fits.
            match = next((alias for alias in aliases if alias in unclaimed), aliases[0])
        mapping[source] = match
        unclaimed.discard(match)
    return [(source, mapping[source]) for source in source_chroms if source in mapping]
