"""Help entries for ``inspect``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "inspect": _h(
        "Prints a summary for BAM/CRAM (cached as manifests/<input file name>.wgse_info.json; "
        "with --format also <input file name>_chromosomes and _qc as .tsv or .parquet), "
        "FASTQ (writes nothing), VCF/gVCF/BCF (writes nothing), or diploid consensus FASTA "
        "(.dfna; with --detailed also <stem>_dfasta_info.html).",
        "wgsextract inspect --input sample.cram",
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
