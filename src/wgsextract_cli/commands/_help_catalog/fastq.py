"""Help entries for ``fastq``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "fastq info": _h(
        "Nothing; prints each FASTQ and the totals (large files' reads estimated).",
        "wgsextract fastq info --input sample_R1.fastq.gz",
        "wgsextract info --input sample_S1_L001_R1_001.fastq.gz",
    ),
    "fastq archive": _h(
        "A new .wgfq archive (--output). Source files are not modified.",
        "wgsextract fastq archive --r1 sample_R1.fastq.gz --output sample.wgfq",
        "wgsextract fastq archive --r1 sample_R1.fastq.gz --r2 sample_R2.fastq.gz --output sample.wgfq",
    ),
    "fastq merge": _h(
        "<sample>_R1.fastq.gz and _R2 (or _interleaved, or .fastq.gz single-end), "
        "BGZF, in the output folder; a run or lane kept apart adds _<flowcell> or "
        "_L<lane>. Source files are not modified.",
        "wgsextract fastq merge --input sample_S1_L001_R1_001.fastq.gz --merge-lanes",
        "wgsextract fastq merge --input sample_S1_L001_R1_001.fastq.gz --merge-lanes "
        "--interleave",
    ),
    "fastq split": _h(
        "<sample>[_<flowcell>][_L<lane>][_R1|_R2].fastq.gz, BGZF, one per part, "
        "with each part's read count. The source file is not modified.",
        "wgsextract fastq split --input sample_interleaved.fastq.gz --split-pairs",
        "wgsextract fastq split --input sample_R1.fastq.gz --split-runs",
    ),
    "fastq restore": _h(
        "Verified uncompressed FASTQ (--output and, for pairs, --output-r2).",
        "wgsextract fastq restore --input sample.wgfq --output sample.fastq",
        "wgsextract fastq restore --input sample.wgfq --output sample_R1.fastq --output-r2 sample_R2.fastq",
    ),
}
