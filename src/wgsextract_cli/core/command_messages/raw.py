"""Shared CLI help and log messages for the ``raw`` commands."""

CLI_HELP = {
    "cmd_raw": "Diploid consensus FASTA (.dfna) tools.",
    "cmd_raw-to-fasta": "Convert gVCF/VCF or BAM/CRAM to diploid consensus FASTA (.dfna.gz).",
    "cmd_raw-from-fasta": "Convert diploid consensus FASTA (.dfna) to gVCF.",
    "cmd_raw-info": "Inspect a diploid consensus FASTA (.dfna) file.",
    "cmd_raw-compare": "Compare two .dfna files, or a .dfna against a microarray RAW file.",
    "cmd_raw-phase": "Phase a child .dfna into maternal and paternal haploid FASTAs.",
}

LOG_MESSAGES = {
    "raw_to_fasta_writing": "Writing diploid consensus FASTA to {output}...",
    "raw_to_fasta_calling_gvcf": "Calling the gVCF of {input} (SNPs, indels and reference blocks) to convert...",
    "raw_from_fasta_writing": "Writing gVCF from diploid consensus FASTA to {output}...",
}
