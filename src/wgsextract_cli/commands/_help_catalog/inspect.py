"""Help entries for ``inspect``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "inspect": _h(
        "Prints a summary for BAM/CRAM (caches manifests/<input>.wgse_info.json; "
        "--format saves tables), FASTQ, VCF/gVCF/BCF, or dFASTA (--detailed saves HTML).",
        "wgsextract inspect --input sample.cram --detailed",
        "wgsextract inspect --input sample_R1.fastq.gz",
        "wgsextract inspect --input sample.vcf.gz",
        "wgsextract inspect --input sample.dfna.gz --detailed",
    ),
    "inspect build": _h(
        "Prints the reference the BAM/CRAM was aligned to; writes no files.",
        "wgsextract inspect build --input sample.bam",
    ),
}
