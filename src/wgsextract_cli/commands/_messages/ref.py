"""Messages for the ref commands."""

CLI_HELP = {
    "cmd_ref-cadd": "Download CADD deleteriousness scores. Includes v1.7 scores for all possible SNVs and gnomAD indels, plus tabix indexes (~85 GB per build).",
    "cmd_ref-gerp": "Download GERP++ conservation bigWigs. Sources are Ensembl for hg38 (~9.6 GB) and UCSC for hg19 (~7.6 GB).",
    "cmd_ref-index": "Index a FASTA (.fai, .dict, aligner index), or build its --dense-sa file.",
    "cmd_ref-list": "List catalog reference genomes and their local library status, or a FASTA's --dense-sa files.",
    "cmd_ref-get": "Download a catalog reference genome, or a FASTA from --url to --out.",
    "cmd_ref-remove": "Remove a catalog reference genome and its indexes from the library, or only a FASTA's --dense-sa files.",
    "cmd_ref-check": "Verify a reference FASTA and indexes, or count N bases (--count-ns).",
    "cmd_ref-gene-map": "Download or delete hg19/hg38 gene maps. They enable VCF filters by gene name and supply RefSeq transcript and exon models to the genome viewer and lookup gene.",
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
