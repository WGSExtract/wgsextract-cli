"""Shared CLI help and log messages for the ``raw`` commands."""

CLI_HELP = {
    "cmd_raw": "Transform diploid consensus FASTA (.dfna) and RAW genotype files.",
    "cmd_raw-to-fasta": "Convert a gVCF or VCF into a coordinate-preserving diploid consensus FASTA (.dfna.gz).",
    "cmd_raw-from-fasta": "Convert a diploid consensus FASTA (.dfna / .dfna.gz) back into a standard gVCF.",
}

LOG_MESSAGES = {
    "raw_to_fasta_writing": "Writing diploid consensus FASTA to {output}...",
    "raw_from_fasta_writing": "Writing gVCF from diploid consensus FASTA to {output}...",
}
