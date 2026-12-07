"""Help entries for ``bam``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "bam identify": _h(
        "Prints the reference the file was aligned to; writes no files.",
        "wgsextract bam identify --input sample.bam",
    ),
    "bam to-cram": _h(
        "<input stem>.cram (+ .crai).",
        "wgsextract bam to-cram --input sample.bam --ref hs38.fa",
    ),
    "bam to-bam": _h(
        "<input stem>.bam (+ .bai).",
        "wgsextract bam to-bam --input sample.cram",
    ),
    "bam unalign": _h(
        "<input stem>_R1.fastq.gz and _R2.fastq.gz, or the FASTQs --r1/--r2 "
        "name (and --se).",
        "wgsextract bam unalign --input sample.cram",
    ),
    "bam to-ubam": _h(
        "<input stem>_unaligned.bam: queryname-sorted unaligned reads.",
        "wgsextract bam to-ubam --input sample.cram",
        "wgsextract bam to-ubam --r1 sample_R1.fastq.gz --r2 sample_R2.fastq.gz "
        "--sample NA12878",
    ),
}
