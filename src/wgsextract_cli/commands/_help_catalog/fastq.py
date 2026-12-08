"""Help entries for ``fastq``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "fastq info": _h(
        "Nothing; prints each FASTQ and the totals (large files' reads estimated).",
        "wgsextract fastq info --input sample_R1.fastq.gz",
        "wgsextract info --input sample_S1_L001_R1_001.fastq.gz",
    ),
    "fastq merge": _h(
        "<sample>_R1.fastq.gz and _R2 (or _interleaved, or .fastq.gz single-end), "
        "BGZF, in the output folder; a run or lane kept apart adds _<flowcell> or "
        "_L<lane>. Source files are not modified.",
        "wgsextract fastq merge --input sample_S1_L001_R1_001.fastq.gz --merge-lanes",
        "wgsextract fastq merge --input sample_S1_L001_R1_001.fastq.gz --merge-lanes "
        "--interleave",
    ),
}
