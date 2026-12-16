"""Help entries for ``fastq``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "fastq info": _h(
        "Nothing; prints each FASTQ and the totals (large files' reads estimated).",
        "wgsextract fastq info --input sample_R1.fastq.gz",
        "wgsextract info --input sample_S1_L001_R1_001.fastq.gz",
    ),
}
