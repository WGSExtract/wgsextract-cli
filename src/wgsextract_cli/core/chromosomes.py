"""Chromosome spelling and aliases, independent of file format."""

import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from wgsextract_cli.core._context_state import execution

MITOCHONDRIAL_ALIASES = ("chrM", "MT", "chrMT", "M")
_VENDOR_CHROMS = {"23": "X", "24": "Y", "25": "X", "26": "MT", "XY": "X"}
_AADR_CHROMS = {"23": "X", "24": "Y", "90": "MT"}

# (RefSeq, GenBank) names of each primary chromosome in GRCh37, GRCh38 and
# T2T-CHM13v2.0, from NCBI's assembly reports (GCA_000001405.14,
# GCA_000001405.29 and GCA_009914755.4). The version is part of the name: it
# identifies the assembly, so another version is another sequence.
_CHROMOSOME_ACCESSIONS: dict[str, tuple[tuple[str, ...], ...]] = {
    "1": (
        ("NC_000001.10", "CM000663.1"),
        ("NC_000001.11", "CM000663.2"),
        ("NC_060925.1", "CP068277.2"),
    ),
    "2": (
        ("NC_000002.11", "CM000664.1"),
        ("NC_000002.12", "CM000664.2"),
        ("NC_060926.1", "CP068276.2"),
    ),
    "3": (
        ("NC_000003.11", "CM000665.1"),
        ("NC_000003.12", "CM000665.2"),
        ("NC_060927.1", "CP068275.2"),
    ),
    "4": (
        ("NC_000004.11", "CM000666.1"),
        ("NC_000004.12", "CM000666.2"),
        ("NC_060928.1", "CP068274.2"),
    ),
    "5": (
        ("NC_000005.9", "CM000667.1"),
        ("NC_000005.10", "CM000667.2"),
        ("NC_060929.1", "CP068273.2"),
    ),
    "6": (
        ("NC_000006.11", "CM000668.1"),
        ("NC_000006.12", "CM000668.2"),
        ("NC_060930.1", "CP068272.2"),
    ),
    "7": (
        ("NC_000007.13", "CM000669.1"),
        ("NC_000007.14", "CM000669.2"),
        ("NC_060931.1", "CP068271.2"),
    ),
    "8": (
        ("NC_000008.10", "CM000670.1"),
        ("NC_000008.11", "CM000670.2"),
        ("NC_060932.1", "CP068270.2"),
    ),
    "9": (
        ("NC_000009.11", "CM000671.1"),
        ("NC_000009.12", "CM000671.2"),
        ("NC_060933.1", "CP068269.2"),
    ),
    "10": (
        ("NC_000010.10", "CM000672.1"),
        ("NC_000010.11", "CM000672.2"),
        ("NC_060934.1", "CP068268.2"),
    ),
    "11": (
        ("NC_000011.9", "CM000673.1"),
        ("NC_000011.10", "CM000673.2"),
        ("NC_060935.1", "CP068267.2"),
    ),
    "12": (
        ("NC_000012.11", "CM000674.1"),
        ("NC_000012.12", "CM000674.2"),
        ("NC_060936.1", "CP068266.2"),
    ),
    "13": (
        ("NC_000013.10", "CM000675.1"),
        ("NC_000013.11", "CM000675.2"),
        ("NC_060937.1", "CP068265.2"),
    ),
    "14": (
        ("NC_000014.8", "CM000676.1"),
        ("NC_000014.9", "CM000676.2"),
        ("NC_060938.1", "CP068264.2"),
    ),
    "15": (
        ("NC_000015.9", "CM000677.1"),
        ("NC_000015.10", "CM000677.2"),
        ("NC_060939.1", "CP068263.2"),
    ),
    "16": (
        ("NC_000016.9", "CM000678.1"),
        ("NC_000016.10", "CM000678.2"),
        ("NC_060940.1", "CP068262.2"),
    ),
    "17": (
        ("NC_000017.10", "CM000679.1"),
        ("NC_000017.11", "CM000679.2"),
        ("NC_060941.1", "CP068261.2"),
    ),
    "18": (
        ("NC_000018.9", "CM000680.1"),
        ("NC_000018.10", "CM000680.2"),
        ("NC_060942.1", "CP068260.2"),
    ),
    "19": (
        ("NC_000019.9", "CM000681.1"),
        ("NC_000019.10", "CM000681.2"),
        ("NC_060943.1", "CP068259.2"),
    ),
    "20": (
        ("NC_000020.10", "CM000682.1"),
        ("NC_000020.11", "CM000682.2"),
        ("NC_060944.1", "CP068258.2"),
    ),
    "21": (
        ("NC_000021.8", "CM000683.1"),
        ("NC_000021.9", "CM000683.2"),
        ("NC_060945.1", "CP068257.2"),
    ),
    "22": (
        ("NC_000022.10", "CM000684.1"),
        ("NC_000022.11", "CM000684.2"),
        ("NC_060946.1", "CP068256.2"),
    ),
    "X": (
        ("NC_000023.10", "CM000685.1"),
        ("NC_000023.11", "CM000685.2"),
        ("NC_060947.1", "CP068255.2"),
    ),
    "Y": (
        ("NC_000024.9", "CM000686.1"),
        ("NC_000024.10", "CM000686.2"),
        ("NC_060948.1", "CP086569.2"),
    ),
    # The rCRS of GRCh37 and GRCh38. CHM13_MITOCHONDRION is left out.
    "MT": (("NC_012920.1", "J01415.2"),),
    # UCSC hg19's chrM is the older Yoruba sequence, not the rCRS.
    "M": (("NC_001807.4",),),
}
_ACCESSION_CHROMOSOMES = {
    name: (chrom, names)
    for chrom, assemblies in _CHROMOSOME_ACCESSIONS.items()
    for names in assemblies
    for name in names
}

# CHM13's mitochondrion is as long as the rCRS but starts elsewhere, so once it
# stands for chrM no length check can tell the two apart. Only code that knows
# its reference is CHM13 may translate it.
CHM13_MITOCHONDRION = "CP068254.1"

# The build each accession belongs to. GRCh37 and GRCh38 share the rCRS, so a
# mitochondrial accession names none.
_ACCESSION_BUILDS = {
    name: build
    for chrom, assemblies in _CHROMOSOME_ACCESSIONS.items()
    if chrom not in {"MT", "M"}
    for build, names in zip(("hg19", "hg38", "t2t"), assemblies, strict=True)
    for name in names
}

# Each chromosome's length in GRCh37, GRCh38 and T2T-CHM13v2.0.
_CHROMOSOME_LENGTHS: dict[str, tuple[int, ...]] = {
    "1": (249250621, 248956422, 248387328),
    "2": (243199373, 242193529, 242696752),
    "3": (198022430, 198295559, 201105948),
    "4": (191154276, 190214555, 193574945),
    "5": (180915260, 181538259, 182045439),
    "6": (171115067, 170805979, 172126628),
    "7": (159138663, 159345973, 160567428),
    "8": (146364022, 145138636, 146259331),
    "9": (141213431, 138394717, 150617247),
    "10": (135534747, 133797422, 134758134),
    "11": (135006516, 135086622, 135127769),
    "12": (133851895, 133275309, 133324548),
    "13": (115169878, 114364328, 113566686),
    "14": (107349540, 107043718, 101161492),
    "15": (102531392, 101991189, 99753195),
    "16": (90354753, 90338345, 96330374),
    "17": (81195210, 83257441, 84276897),
    "18": (78077248, 80373285, 80542538),
    "19": (59128983, 58617616, 61707364),
    "20": (63025520, 64444167, 66210255),
    "21": (48129895, 46709983, 45090682),
    "22": (51304566, 50818468, 51324926),
    "X": (155270560, 156040895, 154259566),
    "Y": (59373566, 57227415, 62460029),
    "MT": (16_569,),
    "M": (16_571,),
}


def assembly_lengths(build: str) -> dict[str, int]:
    """Primary nuclear chromosomes and rCRS mitochondrion for a synthetic assembly."""
    index = ("hg19", "hg38", "t2t").index(build)
    return {
        name: lengths[index]
        for name, lengths in _CHROMOSOME_LENGTHS.items()
        if len(lengths) == 3
    } | {"MT": _CHROMOSOME_LENGTHS["MT"][0]}


def autosome_lengths(build: str) -> dict[str, int] | None:
    """Bare autosome names and lengths for hg19, hg38 or t2t, else None."""
    builds = ("hg19", "hg38", "t2t")
    if build not in builds:
        return None
    i = builds.index(build)
    return {str(c): _CHROMOSOME_LENGTHS[str(c)][i] for c in range(1, 23)}


_ACCESSION_LENGTHS = {
    name: length
    for chrom, assemblies in _CHROMOSOME_ACCESSIONS.items()
    for length, names in zip(_CHROMOSOME_LENGTHS[chrom], assemblies, strict=True)
    for name in names
}

# The builds each mitochondrion belongs to.
_MITOCHONDRIA: dict[str, frozenset[str]] = {
    "NC_012920.1": frozenset({"hg19", "hg38"}),
    "J01415.2": frozenset({"hg19", "hg38"}),
    "NC_001807.4": frozenset({"hg19"}),
    CHM13_MITOCHONDRION: frozenset({"t2t"}),
}

T2T_ACCESSIONS = frozenset(
    {
        CHM13_MITOCHONDRION,
        *(
            name
            for chrom, assemblies in _CHROMOSOME_ACCESSIONS.items()
            if chrom not in {"MT", "M"}
            for name in assemblies[-1]
        ),
    }
)


# Any version of a human primary chromosome's accession, known here or not.
_PRIMARY_ACCESSION = re.compile(
    r"(?:NC_0000(?:0[1-9]|1\d|2[0-4])|NC_0609(?:2[5-9]|3\d|4[0-8])"
    r"|CM0006(?:6[3-9]|7\d|8[0-6])|CP0682(?:5[4-9]|6\d|7[0-7])|CP08656[89]"
    r"|NC_012920|J01415|NC_001807)\.\d+",
    re.IGNORECASE,
)
_PRIMARY_CHROMOSOMES = frozenset((*map(str, range(1, 23)), "X", "Y", "M", "MT"))


def accession_names_enabled() -> bool:
    """Whether the running command may read accessions as chromosome names; see
    ``accession_scope``. Outside a command it may."""
    context = execution.get()
    return context is None or context.accession_names


def is_primary_accession(name: str) -> bool:
    """Whether a name is any version of a primary chromosome's accession."""
    return _PRIMARY_ACCESSION.fullmatch(name) is not None


def accession_names_usable(names: Iterable[str]) -> bool:
    """Whether a file with these contigs leaves accession names usable: it has
    none, or names every primary chromosome it holds by accession, all from one
    build. Otherwise what a name stands for would depend on its neighbours. A
    mitochondrial accession alone, or a version not known here, shows no build."""
    accessions, ordinary = set(), False
    for name in names:
        if is_primary_accession(name):
            accessions.add(name.upper())
        elif re.sub("^chr", "", name, flags=re.IGNORECASE).upper() in (
            _PRIMARY_CHROMOSOMES
        ):
            ordinary = True
    if not accessions:
        return True
    builds = {_ACCESSION_BUILDS.get(name) for name in accessions - _MITOCHONDRIA.keys()}
    if ordinary or len(builds) != 1 or None in builds:
        return False
    return all(
        builds <= _MITOCHONDRIA[name] for name in accessions & _MITOCHONDRIA.keys()
    )


def _known_accession(name: str) -> tuple[str, tuple[str, ...]] | None:
    """The chromosome and synonyms of an accession, if the run may read it."""
    known = _ACCESSION_CHROMOSOMES.get(name.upper())
    return known if known and accession_names_enabled() else None


def accession_chromosome(name: str) -> str | None:
    """The bare chromosome (1, X, MT) a RefSeq or GenBank accession names, or
    None for any other name, an unplaced contig's accession included."""
    if len(name) < 8:  # every other primary name: skip the case folding
        return None
    known = _known_accession(name)
    return known[0] if known else None


def accession_length(name: str) -> int | None:
    """The length of the primary chromosome an accession names, for a header
    that leaves it out. None for any other name."""
    return _ACCESSION_LENGTHS[name.upper()] if _known_accession(name) else None


def is_chm13_mitochondrion(name: str) -> bool:
    return name.upper() == CHM13_MITOCHONDRION and accession_names_enabled()


def accession_builds(names: Iterable[str]) -> set[str]:
    """The builds (hg19, hg38, t2t) whose accessions are among ``names``."""
    builds = {b for name in names if (b := _ACCESSION_BUILDS.get(name.upper()))}
    return builds if accession_names_enabled() else set()


def named_builds(lengths: Mapping[str, Any]) -> set[str]:
    """The builds shown by names that include an accession: the accessions' own,
    and those of the lengths beside them. Empty without an accession, as a
    reference with ordinary names may mix builds (CHM13v11Y has GRCh38's chrY)."""
    builds = accession_builds(lengths)
    return builds | _length_builds(lengths) if builds else builds


def _length_builds(lengths: Mapping[str, Any]) -> set[str]:
    """The builds the lengths of nuclear chromosomes belong to."""
    return {
        build
        for name, length in lengths.items()
        if (chrom := strip_chr_prefix(name)) not in ("MT", "M")
        for build, known in zip(
            ("hg19", "hg38", "t2t"), _CHROMOSOME_LENGTHS.get(chrom, ()), strict=False
        )
        if length == known
    }


def _has_chm13_nuclear(names: Collection[str]) -> bool:
    """Whether any nuclear chromosome is CHM13's, by accession or length."""
    return "t2t" in accession_builds(names) or (
        isinstance(names, Mapping) and "t2t" in _length_builds(names)
    )


def chromosome_accessions(chrom: str) -> tuple[str, ...]:
    """Every accession of a chromosome given by its standard name."""
    bare = strip_chr_prefix(chrom, ignore_case=True).upper()
    keys = ("MT", "M") if bare in ("M", "MT") else (bare,)
    if not accession_names_enabled():
        return ()
    return tuple(
        name
        for key in keys
        for names in _CHROMOSOME_ACCESSIONS.get(key, ())
        for name in names
    )


def has_chr_prefix(name: str, *, ignore_case: bool = False) -> bool:
    return (name[:3].lower() if ignore_case else name[:3]) == "chr"


def strip_chr_prefix(name: str, *, ignore_case: bool = False) -> str:
    """The bare chromosome name; a primary chromosome's accession is one too."""
    if has_chr_prefix(name, ignore_case=ignore_case):
        return name[3:]
    return accession_chromosome(name) or name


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
    """The exact name first, then aliases, including for nonprimary contigs.

    An accession's aliases are its own assembly's names. A standard name says
    nothing about the assembly, so its accessions are not listed here: use
    ``match_chromosome_name`` to find a chromosome under any name.
    """
    if not chrom:
        return ()
    if known := _known_accession(chrom):
        standard, names = known
        spellings = (
            ("MT", "chrMT", "chrM", "M")
            if standard == "MT"
            else (standard, f"chr{standard}")
        )
        return tuple(dict.fromkeys((chrom, *names, *spellings)))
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


def is_mitochondrial(name: str) -> bool:
    return chromosome_alias_key(name) == "M"


def chromosome_alias_key(name: str) -> str:
    """One key for every name of a chromosome: 1, chr1 and NC_000001.11."""
    bare = strip_chr_prefix(name)
    return "M" if bare.upper() in ("M", "MT") else bare


def different_assemblies(a: str, b: str) -> bool:
    """Whether two accessions name chromosomes of different assemblies, which
    ``chromosome_alias_key`` cannot tell apart."""
    first, second = (_known_accession(name) for name in (a, b))
    return first is not None and second is not None and first[1] != second[1]


def of_another_assembly(accession: str, name: str, lengths: Mapping[str, Any]) -> bool:
    """Whether the length of contig ``name`` shows that it is not the sequence
    ``accession`` stands for, or the other lengths that it is CHM13's chrM."""
    known = _known_accession(accession)
    if known is None:
        return False
    length = lengths.get(name)
    chrom = known[0]
    if isinstance(length, int) and length != _ACCESSION_LENGTHS[accession.upper()]:
        keys = ("MT", "M") if chrom in ("MT", "M") else (chrom,)
        return any(length in _CHROMOSOME_LENGTHS[key] for key in keys)
    # CHM13's chrM is as long as the rCRS, so its other chromosomes must tell.
    # A contig named by accession is the sequence it names.
    if chrom != "MT" or accession_chromosome(name):
        return False
    return _has_chm13_nuclear(lengths)


def rcrs_beside_chm13(a: str, b: str, build: str | None) -> bool:
    """Whether one name is a mitochondrial accession and the other CHM13's own
    chrM, which the build shows even when no length is declared."""
    return (
        build == "t2t"
        and is_mitochondrial(a)
        and is_mitochondrial(b)
        and (accession_chromosome(a) is None) != (accession_chromosome(b) is None)
    )


def match_chromosome_name(
    target: str, available: Iterable[str], *, length: int | None = None
) -> str | None:
    """Return the first spelling of ``target`` present in ``available``.

    An accession is one assembly's sequence. When ``available`` maps names to
    lengths, or ``length`` gives the target's, a contig whose length belongs to
    another assembly does not match. A caller that reports such a mismatch
    itself passes the names alone.

    Nor does an ordinary chrM match a mitochondrial accession beside CHM13's
    chromosomes: it may be CHM13's own, which is as long.
    """
    names = available if isinstance(available, Collection) else set(available)
    accession = accession_chromosome(target)
    for alias in chromosome_aliases(target, ignore_prefix_case=True):
        if alias in names:
            if (
                accession
                and isinstance(available, Mapping)
                and of_another_assembly(target, alias, available)
            ):
                return None
            return alias
    # Checked only once the ordinary names miss: this runs once per record.
    if accession:
        return None
    match = next(
        (
            a
            for a in chromosome_accessions(target)
            if a in names and not of_another_assembly(a, target, {target: length})
        ),
        None,
    )
    if match and is_mitochondrial(match) and _has_chm13_nuclear(names):
        return None
    return match


def _all_names(chrom: str) -> tuple[str, ...]:
    """A name's aliases, with the accessions a standard name may stand for."""
    aliases = chromosome_aliases(chrom, ignore_prefix_case=True)
    if accession_chromosome(chrom):
        return aliases
    return (*aliases, *chromosome_accessions(chrom))


def chromosome_rename_mapping(
    source_chroms: Sequence[str],
    target_chroms: Collection[str],
    *,
    source_lengths: Mapping[str, int] | None = None,
    target_lengths: Mapping[str, int] | None = None,
) -> list[tuple[str, str]]:
    """Reserve exact names, then pair aliases by length and spelling.

    A source accession of unknown length is not paired with a target whose
    length, from ``target_lengths`` or a ``target_chroms`` mapping, belongs to
    another assembly. When both lengths are known the caller compares them.
    """
    known_lengths: Mapping[str, Any] = target_lengths or (
        target_chroms if isinstance(target_chroms, Mapping) else {}
    )
    targets = set(target_chroms)
    chm13 = _has_chm13_nuclear(known_lengths or target_chroms)
    unclaimed = targets.difference(source_chroms)
    choices: dict[str, list[str]] = {}
    for source in source_chroms:
        if source in targets:
            continue
        size = source_lengths.get(source) if source_lengths is not None else None
        aliases = [
            alias
            for alias in _all_names(source)
            if alias in targets
            and (
                size is not None
                or not of_another_assembly(source, alias, known_lengths)
            )
            # As in match_chromosome_name: this chrM may be CHM13's own.
            and not (
                chm13
                and is_mitochondrial(alias)
                and accession_chromosome(alias)
                and not accession_chromosome(source)
            )
        ]
        if not aliases:
            continue
        available = [alias for alias in aliases if alias in unclaimed] or aliases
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
