"""Shared CLI help and log messages for the ``raw`` commands."""

CLI_HELP = {
    "cmd_raw": "Diploid consensus FASTA (.dfna) and RAW genotype tools.",
    "cmd_raw-to-fasta": "Convert gVCF/VCF to diploid consensus FASTA (.dfna.gz).",
    "cmd_raw-from-fasta": "Convert diploid consensus FASTA (.dfna) to gVCF.",
}

LOG_MESSAGES = {
    "raw_to_fasta_writing": "Writing diploid consensus FASTA to {output}...",
    "raw_from_fasta_writing": "Writing gVCF from diploid consensus FASTA to {output}...",
}
