"""Shared messages for the extract commands."""

CLI_HELP = {
    "cmd_bam-subset": "Create a smaller version of your BAM file using a random fraction of reads (e.g. 0.1 for 10%%), the reads in the exome (WES) regions, or both. Useful for testing pipelines quickly or sharing exome data.",
    "cmd_mt-bam": "Copy all mitochondrial reads to BAM. Used for high-resolution mtDNA analysis or maternal haplogroup prediction on services like Mitoverse (Haplogrep). (Format: .BAM)",
    "cmd_mito-fasta": "Write the chrM consensus FASTA. Compatible with yFull (female-only mtDNA upload) and other sequence analysis tools. (Format: .FASTA)",
    "cmd_mito-vcf": "Call mitochondrial variants. Used by Mitoverse (Haplogrep) for haplogroup classification. (Format: .VCF)",
    "cmd_ydna-bam": "Copy all chrY reads to BAM. Compatible with yDNA Warehouse, yTree, and specialized paternal lineage tools. (Format: .BAM)",
    "cmd_ydna-vcf": "Call chrY variants. Used by services like Cladefinder for haplogroup prediction. (Format: .VCF)",
    "cmd_y-mt-extract": "Combine chrY and mitochondrial reads in one BAM. Recommended for yFull (male-only) WGS uploads. (Format: .BAM)",
    "cmd_unmapped": "Extract unaligned reads. Often used to find viral contamination or non-human DNA using services like Kaiju and CosmosID.",
    "cmd_custom": "Extract reads by region or gene.",
    "cmd_hirisplex-s": "Export eye, hair and skin colour SNPs for HIrisPlex-S. Third-party calculator; no prediction or upload.",
    "cmd_region": "Export mtDNA, chrY, both, or autosomes plus chrX as BAM, VCF or consensus FASTA. (Format: .BAM, .VCF, .FASTA)",
    "arg_fraction": "Decimal percentage (e.g. 0.1 for 10%%)",
    "arg_wes": "Keep only the reads in the library's exome (WES) regions",
}

LOG_MESSAGES = {
    "subsetting_file": "Subsetting {fraction} of reads to {output}...",
    "subsetting_wes": "Extracting the reads in the exome regions to {output}...",
    "extracting_mt": "Extracting mtDNA reads ({mt_chr}) to {output}...",
    "extracting_y": "Extracting Y-chromosome reads ({chr_y}) to {output}...",
    "extracting_y_mt": "Extracting Y and MT reads to {output}...",
    "extracting_unmapped": "Extracting unmapped reads to {output}...",
    "extracting_region": "Extracting region {region} to {output}...",
    "calling_mito_variants": "Calling mitochondrial variants to {output}...",
    "calling_y_variants": "Calling Y-chromosome variants to {output}...",
}
