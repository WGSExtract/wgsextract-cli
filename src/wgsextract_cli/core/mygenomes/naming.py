"""Who a file belongs to, from its name: the lab's sample ID for sequencing
results, the tester's name for microarray raw data.

Labs name every file of one test after the kit or sample ID they assigned
(70123456789012.bam, 70123456789012_SA_L001_R1_001.fastq.gz,
NU-ABCD-1234.vcf.gz, NXY12K34_1.fq.gz), sometimes with a second ID such as a
flowcell or order number. Microarray exports, and the names people give them,
carry the tester's name between vendor, chip version and date
(AncestryDNA_v2a_123_Mary_Jones_2018-01-22.zip)."""

from __future__ import annotations

import re

# File-name parts that look like IDs but name a build, lane, read, chunk or depth.
_NOT_ID = re.compile(
    r"^(l\d{3}|s\d{1,3}|r[12]|\d{1,4}|hg\d\d\w*|hs3\d\w*|hs1|grch3\d\w*|b3[67]\w*|"
    r"t2t\w*|chm13\w*|thg\w*|v\d+\w*|\d+x|chr\w+|\w*%|\d{1,2}[a-z]?|bigy\d*(-[a-z]+)?|"
    r"wgsev?\d*|\d+x\d+|(19|20)\d\d[01]\d[0-3]\d|23andme\w*)$",
    re.IGNORECASE,
)
_TOKEN_SPLIT = re.compile(r"[._\s]+")
_EXTENSIONS = frozenset(
    """gz bgz bz2 zip ora zst bam cram sam fastq fq vcf gvcf bcf fa fasta fna cfa bfa hfna
    txt csv tsv json html pdf xls xlsx jpg jpeg png""".split()
)
# Words in microarray file names that are not part of a tester's name.
_NOT_NAME = frozenset(
    """23andme ancestry ancestrydna ftdna familytreedna myheritage livingdna ldna
    selfdecode genome dna data raw full auto autosomal all monly yonly xonly mito
    chrom autoso ff download tested retested build fw new old left right fixed
    noindels indelsonly imputed genotype genotypes mod for tool tools combined
    combinedkit snp snps both ethnicity array export results result file kit
    tellmegen nebula dante yseq nucleus sequencing living the and of y x mt v
    at com""".split()
)
_HUMAN_ID = re.compile(r"^hu[0-9A-F]{6}$", re.IGNORECASE)
_NAME_WORD = re.compile(r"^[^\W\d_]{1,}$")


def stem(name: str) -> str:
    """A file name without its data-format extensions (x.vcf.gz -> x)."""
    while "." in name:
        base, extension = name.rsplit(".", 1)
        if not base or extension.lower() not in _EXTENSIONS:
            break
        name = base
    return name


def is_id(token: str) -> bool:
    """Whether a name part looks like a lab-assigned ID: five or more
    characters, at least one a digit, and not a build, lane or read marker."""
    return (
        len(token) >= 5 and any(c.isdigit() for c in token) and not _NOT_ID.match(token)
    )


def aliases(token: str) -> list[str]:
    """The ID-like parts of a hyphenated ID, which labs also name files by:
    4821 and a1b2c3d4 in 4821-a1b2c3d4-..., NK7QRS2TV5 in NK7QRS2TV5-04-02-22."""
    parts = token.split("-")
    if len(parts) < 2:
        return []
    found = [p for p in parts if is_id(p)]
    if parts[0].isdigit() and len(parts[0]) >= 4:
        found.insert(0, parts[0])
    return [p for p in dict.fromkeys(found) if p != token]


def id_tokens(name: str) -> list[str]:
    """The ID-like parts of a file name, first to last, case-folded, each
    followed by its aliases."""
    found: list[str] = []
    for token in _TOKEN_SPLIT.split(stem(name).casefold()):
        if is_id(token):
            found.append(token)
            found.extend(aliases(token))
        else:
            found.extend(p for p in aliases(token) if is_id(p))
    return list(dict.fromkeys(found))


def tester_name(name: str, ignore: frozenset[str] = frozenset()) -> tuple[str, str]:
    """A microarray file's tester as (display name, grouping key); both empty
    when its name holds no personal name. Words in ``ignore`` (the names of
    the folders it is in, such as a project code) are left out. A Harvard PGP
    participant ID (hu0A1B2C) identifies the tester across files named
    differently; otherwise the key is the name's words, BettyAnn read as
    Betty Ann."""
    words: list[str] = []
    human = ""
    for token in re.split(r"[._\-\s]+", stem(name)):
        if _HUMAN_ID.match(token):
            human = token[:2].lower() + token[2:].upper()
        elif (
            _NAME_WORD.match(token)
            and token.casefold() not in _NOT_NAME
            and token.casefold() not in ignore
        ):
            words.append(token)
    display = " ".join(words + ([human] if human else []))
    split = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", " ".join(words)).casefold()
    return display, human.casefold() if human else split
