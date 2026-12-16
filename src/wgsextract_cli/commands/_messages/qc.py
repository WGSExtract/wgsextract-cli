"""Messages for the qc commands."""

CLI_HELP = {
    "cmd_vcf-qc": "Report variant quality metrics for a VCF.",
    "cmd_fake-data": "Generate fake BAM, CRAM, VCF, and FASTQ files for testing. BAM generation defaults to the fast streaming reference-backed SNP simulator.",
    "cmd_fastqc": "The industry-standard quality check for raw reads. Produces a visual report of base quality, GC content, and adapter contamination.",
    "cmd_fastp": "An ultra-fast all-in-one pre-processor. Automatically trims adapters and filters low-quality reads while generating a QC report.",
    "cmd_qc": "Quality control for raw reads, alignments and VCFs (coverage, fastp, FastQC, contamination, VCF stats) and test data generation.",
    "cmd_qc-coverage": "Calculate per-chromosome breadth and depth of coverage (exact with samtools coverage, or sampled estimate with --quick).",
    "cmd_qc-contamination": "Estimate how much of a GRCh37/38 BAM/CRAM's DNA comes from another person (VerifyBamID2 FREEMIX). Optional: Linux and macOS, install with `pixi install -e verifybamid2`.",
}

LOG_MESSAGES = {
    "vcf_stats": "Running bcftools stats on {input} to {output}",
    "running_fastp": "Running fastp on {input}",
    "running_fastqc": "Running FastQC on {input}",
}
