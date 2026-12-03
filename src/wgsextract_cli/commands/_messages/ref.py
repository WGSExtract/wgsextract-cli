"""Messages for the ref commands."""

CLI_HELP = {
    "cmd_ref-cadd": "Download CADD deleteriousness scores. Includes v1.7 scores for all possible SNVs and gnomAD indels, plus tabix indexes (~85 GB per build).",
    "cmd_ref-gerp": "Download GERP++ conservation bigWigs. Sources are Ensembl for hg38 (~9.6 GB) and UCSC for hg19 (~7.6 GB).",
    "cmd_ref-index": "Prepare a FASTA file for use by indexing it. This is required before you can align reads or call variants against it.",
    "cmd_ref-download": "Download a reference FASTA from a URL (--url) to a path (--out). For curated hg19/hg38/T2T genomes use 'ref library --install'.",
    "cmd_ref-verify": "Ensure your reference genome file isn't corrupted and has all the necessary companion files (indexes, dicts).",
    "cmd_ref-count-ns": "Calculate the percentage of 'N' (unknown) bases in a genome. Useful for understanding the 'mappability' of different reference builds.",
    "cmd_ref-gene-map": "Download or delete hg19/hg38 gene maps. They enable VCF filters by gene name and supply RefSeq transcript and exon models to the genome viewer and info gene.",
    "cmd_ref-library": "Opens the interactive reference manager to help you organize and download genomic data.",
}

LOG_MESSAGES = {
    "del_genemap_success": "Successfully deleted Gene Maps.",
    "del_genemap_failed": "Failed to delete Gene Maps.",
    "dl_genemap_success": "Successfully downloaded Gene Maps.",
    "dl_genemap_failed": "Gene Map download cancelled or failed.",
    "analyzing_ns": "Analyzing N segments in {path}",
    "ref_downloading": "Downloading {url} to {path}",
    "ref_indexing": "Indexing {path} with faidx",
    "ref_creating_dict": "Creating dict {path}",
    "ref_verifying": "Verifying integrity of {path}...",
    "ref_gzip_test": "Running gzip integrity test...",
    "ref_gzip_ok": "Gzip integrity: OK",
    "ref_faidx_check": "Running samtools faidx check...",
    "ref_faidx_ok": "Samtools faidx: OK",
    "ref_valid": "Reference {filename} appears to be valid.",
}
