"""Shared CLI help and log messages for the ``consensus`` commands."""

CLI_HELP = {
    "cmd_consensus-dfasta": "Convert gVCF/VCF or BAM/CRAM to diploid consensus FASTA (.dfna.gz).",
    "cmd_consensus-hfasta": "Build guaranteed-haploid consensus FASTA (.hfna.gz) for chrM or chrY.",
    "cmd_consensus-to-gvcf": "Convert diploid consensus FASTA (.dfna) to gVCF.",
    "cmd_consensus-compare": "Compare two .dfna files, or a .dfna against a microarray RAW file.",
    "cmd_consensus-phase": "Phase a child .dfna into maternal and paternal haploid FASTAs.",
}

LOG_MESSAGES = {
    "consensus_dfasta_writing": "Writing diploid consensus FASTA to {output}...",
    "consensus_dfasta_calling_gvcf": "Calling the gVCF of {input} (SNPs, indels and reference blocks) to convert...",
    "consensus_hfasta_writing": "Writing haploid consensus FASTA ({target}) to {output}...",
    "consensus_hfasta_calling_gvcf": "Calling haploid {contig} gVCF (SNVs, indels and reference blocks) from {input}...",
    "consensus_to_gvcf_writing": "Writing gVCF from diploid consensus FASTA to {output}...",
}
