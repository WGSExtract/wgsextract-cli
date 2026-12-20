"""Shared CLI help and log messages for the ``consensus`` commands."""

CLI_HELP = {
    "cmd_consensus-cfasta": "Convert gVCF/VCF or BAM/CRAM to consensus FASTA (.cfa.gz).",
    "cmd_consensus-hfasta": "Build guaranteed-haploid consensus FASTA (.hfna.gz) for chrM or chrY.",
    "cmd_consensus-to-gvcf": "Convert consensus FASTA (.cfa) to gVCF.",
    "cmd_consensus-compare": "Compare two .cfa files, or a .cfa against a microarray RAW file.",
    "cmd_consensus-phase": "Phase a child .cfa into maternal and paternal haploid FASTAs.",
}

LOG_MESSAGES = {
    "consensus_cfasta_writing": "Writing consensus FASTA to {output}...",
    "consensus_cfasta_calling_gvcf": "Calling the gVCF of {input} (SNPs, indels and reference blocks) to convert...",
    "consensus_hfasta_writing": "Writing haploid consensus FASTA ({target}) to {output}...",
    "consensus_hfasta_calling_gvcf": "Calling haploid {contig} gVCF (SNVs, indels and reference blocks) from {input}...",
    "consensus_to_gvcf_writing": "Writing gVCF from consensus FASTA to {output}...",
}
