"""Help entries for ``raw``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "raw compare": _h(
        "Concordance report (.tsv + .html) for two .dfna files or .dfna vs microarray RAW.",
        "wgsextract raw compare --input a.dfna.gz --input2 b.dfna.gz",
    ),
    "raw phase": _h(
        "Maternal & paternal haploid FASTAs (.hfna.gz) from child + parent .dfna.",
        "wgsextract raw phase --input child.dfna.gz --mother mom.dfna.gz --father dad.dfna.gz",
    ),
}
